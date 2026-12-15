"""WP-07: Reproducible backtest pairing and evaluation engine.

Hard rules:
- Pair ONLY validated `data_status == 'OBSERVED'` station observations with forecasts by matching
  (case_id, valid_time, canonical forecast location/station rule, variable).
- Hybrid location/station pairing rule:
  1. CWA township forecasts: derive and preserve canonical identity `township:<geocode>:<town_name>`
     and pair ONLY with observations whose `town` matches `town_name` (never across unrelated townships).
  2. Point forecasts (`case:<case_id>:...`): require either an explicit `location_station_map` entry
     OR an explicit, configurable `PointPairingPolicy` (max distance, max |elevation_diff|, allowed
     station roles) evaluated against target coordinates/elevation and station metadata. Never invent
     thresholds silently; if neither is explicitly provided, fail closed with 0 paired stations.
  3. Direct station forecasts (`station:<station_id>`): pair ONLY with matching `station_id`.
  4. Unmapped, malformed, missing, or mismatched identifiers (`case_id`, `location_key`, `station_id`,
     `town`, coordinates/elevation, or `selection_role`) MUST fail closed.
- Never substitute forecasts or reanalysis for missing observations.
- Return "N/A" whenever paired sample count is 0; always disclose sample sizes, denominators,
  coverage percentages, and spatial/elevation mismatch between station and forecast point.
- Preserve original decision records append-only; evaluation never mutates historical decisions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from reliability import parse_iso_timestamp, utc_now_iso
from stations import haversine_km


PAIRABLE_NUMERIC_VARS = (
    "temperature_c",
    "relative_humidity_pct",
    "wind_speed_ms",
    "precipitation_mm",
)

# Documented default point-forecast policy for opt-in callers (e.g., app.py / cli.py via config.py).
# `run_backtest_report()` itself never applies this silently; callers must pass a policy or mapping explicitly.
DEFAULT_POINT_PAIRING_MAX_DISTANCE_KM = 15.0
DEFAULT_POINT_PAIRING_MAX_ELEVATION_DIFF_M = 300.0
DEFAULT_POINT_PAIRING_ALLOWED_ROLES: Tuple[str, ...] = (
    "primary_elevation_match",
    "nearest_geographic_station",
    "flanking_reference",
)


@dataclass(frozen=True)
class PointPairingPolicy:
    """Explicit, configurable spatial and station-role gate for point forecasts (`case:<case_id>:...`)."""

    max_distance_km: float
    max_abs_elevation_diff_m: float
    allowed_station_roles: Tuple[str, ...]

    def __post_init__(self) -> None:
        if not math.isfinite(self.max_distance_km) or self.max_distance_km < 0:
            raise ValueError("max_distance_km must be a finite non-negative number")
        if not math.isfinite(self.max_abs_elevation_diff_m) or self.max_abs_elevation_diff_m < 0:
            raise ValueError("max_abs_elevation_diff_m must be a finite non-negative number")
        cleaned_roles = tuple(str(r).strip() for r in self.allowed_station_roles if str(r).strip())
        if not cleaned_roles:
            raise ValueError("allowed_station_roles must be a non-empty collection of documented roles")
        object.__setattr__(self, "allowed_station_roles", cleaned_roles)

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "max_distance_km": float(self.max_distance_km),
            "max_abs_elevation_diff_m": float(self.max_abs_elevation_diff_m),
            "allowed_station_roles": list(self.allowed_station_roles),
        }


def _clean_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _to_finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _extract_target_coords(
    target_location: Any,
    expected_case_id: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extract runtime target coordinates/elevation without leaking exact private coords in reports."""
    if target_location is None:
        return None, None
    if isinstance(target_location, Mapping):
        t_case = _clean_str(target_location.get("case_id"))
        lat = _to_finite_float(target_location.get("latitude"))
        lon = _to_finite_float(target_location.get("longitude"))
        elev = _to_finite_float(target_location.get("elevation_m"))
    else:
        t_case = _clean_str(getattr(target_location, "case_id", None))
        lat = _to_finite_float(getattr(target_location, "latitude", None))
        lon = _to_finite_float(getattr(target_location, "longitude", None))
        elev = _to_finite_float(getattr(target_location, "elevation_m", None))

    if t_case is not None and t_case != expected_case_id:
        return None, f"target_location_case_mismatch:{t_case}!={expected_case_id}"
    if lat is None or lon is None or elev is None:
        return None, "target_location_missing_coords_or_elevation"
    return {"latitude": lat, "longitude": lon, "elevation_m": elev}, None


def derive_forecast_location_identity(
    row: Mapping[str, Any],
    *,
    expected_case_id: str,
    explicit_map_keys: Optional[Iterable[str]] = None,
) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """Derive and validate the canonical forecast location identity; fail closed on missing/malformed keys.

    Supported canonical identities:
    - CWA township forecast: `township:<geocode>:<town_name>`
    - Point forecast: `case:<case_id>:<suffix>`
    - Direct station forecast: `station:<station_id>`
    - Custom explicit key: only if listed in `explicit_map_keys`
    """
    raw_key = _clean_str(row.get("location_key"))
    prov = row.get("provenance") if isinstance(row.get("provenance"), Mapping) else {}
    model = _clean_str(row.get("model")) or ""
    source = _clean_str(row.get("source")) or ""
    is_cwa_township = (
        (raw_key is not None and raw_key.startswith("township:"))
        or model.startswith("cwa_F-D")
        or source == "cwa_township_forecast"
    )

    if is_cwa_township:
        prov_geocode = _clean_str(prov.get("geocode"))
        prov_town = _clean_str(prov.get("town_name"))
        if raw_key is not None:
            parts = raw_key.split(":")
            if len(parts) != 3 or parts[0] != "township":
                return None, "malformed_township_location_key"
            geocode = _clean_str(parts[1])
            town_name = _clean_str(parts[2])
            if not geocode or not town_name:
                return None, "incomplete_township_location_key"
            if prov_geocode is not None and prov_geocode != geocode:
                return None, f"inconsistent_township_geocode:{geocode}!={prov_geocode}"
            if prov_town is not None and prov_town != town_name:
                return None, f"inconsistent_township_name:{town_name}!={prov_town}"
        else:
            if not prov_geocode or not prov_town:
                return None, "missing_township_location_identifier"
            geocode = prov_geocode
            town_name = prov_town
        canonical_key = f"township:{geocode}:{town_name}"
        return {
            "location_type": "township",
            "location_key": canonical_key,
            "geocode": geocode,
            "town_name": town_name,
        }, None

    if raw_key is None:
        return None, "missing_location_key"

    if raw_key.startswith("station:"):
        parts = raw_key.split(":", 1)
        sid = _clean_str(parts[1]) if len(parts) == 2 else None
        if not sid or ":" in sid:
            return None, "malformed_station_location_key"
        return {
            "location_type": "station",
            "location_key": f"station:{sid}",
            "station_id": sid,
        }, None

    if raw_key.startswith("case:"):
        parts = raw_key.split(":")
        if len(parts) < 3:
            return None, "malformed_case_location_key"
        loc_case = _clean_str(parts[1])
        suffix = ":".join(p.strip() for p in parts[2:])
        if not loc_case or not suffix:
            return None, "incomplete_case_location_key"
        if loc_case != expected_case_id:
            return None, f"forecast_location_case_mismatch:{loc_case}!={expected_case_id}"
        return {
            "location_type": "point_case",
            "location_key": f"case:{loc_case}:{suffix}",
            "case_id": loc_case,
        }, None

    map_keys = set(explicit_map_keys or ())
    if raw_key in map_keys:
        return {
            "location_type": "mapped_custom",
            "location_key": raw_key,
        }, None

    return None, f"unmapped_or_unsupported_location_key:{raw_key}"


def _resolve_station_spatial_context(
    sid: str,
    obs_hours: Mapping[str, Mapping[str, Any]],
    station_meta: Mapping[str, Any],
    target_coords: Optional[Mapping[str, float]],
) -> Dict[str, Any]:
    """Resolve station town, role, distance_km, and elevation_diff_m without inventing values."""
    # Prefer latest observation row with metadata, falling back to station_metadata
    obs_town: Optional[str] = None
    obs_role: Optional[str] = None
    obs_lat: Optional[float] = None
    obs_lon: Optional[float] = None
    obs_alt: Optional[float] = None
    obs_name: Optional[str] = None
    for hr in sorted(obs_hours.keys(), reverse=True):
        o_row = obs_hours[hr]
        if obs_name is None:
            obs_name = _clean_str(o_row.get("station_name"))
        if obs_town is None:
            obs_town = _clean_str(o_row.get("town"))
        if obs_role is None:
            obs_role = _clean_str(o_row.get("selection_role"))
        if obs_lat is None:
            obs_lat = _to_finite_float(o_row.get("station_lat"))
        if obs_lon is None:
            obs_lon = _to_finite_float(o_row.get("station_lon"))
        if obs_alt is None:
            obs_alt = _to_finite_float(o_row.get("station_alt_m"))

    meta_town = _clean_str(station_meta.get("town"))
    town_conflict = obs_town is not None and meta_town is not None and obs_town != meta_town
    resolved_town = None if town_conflict else (obs_town or meta_town)

    meta_role = _clean_str(station_meta.get("selection_role"))
    role_conflict = obs_role is not None and meta_role is not None and obs_role != meta_role
    resolved_role = None if role_conflict else (obs_role or meta_role)

    st_lat = obs_lat if obs_lat is not None else _to_finite_float(station_meta.get("station_lat"))
    st_lon = obs_lon if obs_lon is not None else _to_finite_float(station_meta.get("station_lon"))
    st_alt = obs_alt if obs_alt is not None else _to_finite_float(station_meta.get("station_alt_m"))

    distance_km: Optional[float] = None
    elevation_diff_m: Optional[float] = None
    if target_coords is not None and st_lat is not None and st_lon is not None:
        distance_km = round(
            haversine_km(target_coords["latitude"], target_coords["longitude"], st_lat, st_lon),
            2,
        )
    else:
        distance_km = _to_finite_float(station_meta.get("distance_km"))

    if target_coords is not None and st_alt is not None:
        elevation_diff_m = round(st_alt - target_coords["elevation_m"], 1)
    else:
        elevation_diff_m = _to_finite_float(station_meta.get("elevation_diff_m"))

    return {
        "station_name": _clean_str(station_meta.get("station_name")) or obs_name,
        "town": resolved_town,
        "town_conflict": town_conflict,
        "selection_role": resolved_role,
        "role_conflict": role_conflict,
        "distance_km": distance_km,
        "elevation_diff_m": elevation_diff_m,
    }


def _evaluate_station_pairing(
    loc_identity: Mapping[str, str],
    sid: str,
    station_ctx: Mapping[str, Any],
    *,
    location_station_map: Mapping[str, Tuple[str, ...]],
    point_pairing_policy: Optional[PointPairingPolicy],
    target_coords_error: Optional[str],
) -> Tuple[bool, str]:
    """Decide whether station `sid` is allowed to pair with `loc_identity` (fail-closed)."""
    loc_type = loc_identity["location_type"]
    loc_key = loc_identity["location_key"]

    if loc_type == "township":
        if station_ctx["town_conflict"]:
            return False, "conflicting_station_town"
        st_town = station_ctx["town"]
        if not st_town:
            return False, "missing_observation_town"
        target_town = loc_identity["town_name"]
        if st_town != target_town:
            return False, f"township_mismatch:{st_town}!={target_town}"
        return True, f"township_exact_match:{loc_key}"

    if loc_type == "station":
        expected_sid = loc_identity["station_id"]
        if sid != expected_sid:
            return False, f"station_id_mismatch:{sid}!={expected_sid}"
        return True, f"station_exact_match:{expected_sid}"

    if loc_type == "mapped_custom":
        allowed = location_station_map.get(loc_key)
        if not allowed:
            return False, "unmapped_location_key"
        if sid not in allowed:
            return False, f"station_not_in_location_map:{loc_key}"
        return True, f"explicit_location_station_map:{loc_key}"

    if loc_type == "point_case":
        # 1. Explicit station/location mapping takes precedence when configured for this location_key.
        if loc_key in location_station_map:
            allowed = location_station_map[loc_key]
            if not allowed:
                return False, f"empty_location_station_map:{loc_key}"
            if sid not in allowed:
                return False, f"station_not_in_location_map:{loc_key}"
            return True, f"explicit_location_station_map:{loc_key}"

        # 2. Otherwise require an explicit, configurable PointPairingPolicy (no silent invented thresholds).
        if point_pairing_policy is None:
            return False, "unmapped_point_forecast_no_explicit_policy"
        if target_coords_error is not None:
            return False, target_coords_error
        if station_ctx["role_conflict"]:
            return False, "conflicting_station_role"
        role = station_ctx["selection_role"]
        if not role:
            return False, "missing_station_role"
        if role not in point_pairing_policy.allowed_station_roles:
            return False, f"disallowed_station_role:{role}"
        dist_km = station_ctx["distance_km"]
        if dist_km is None:
            return False, "missing_station_distance"
        if dist_km > point_pairing_policy.max_distance_km:
            return False, f"distance_exceeds_threshold:{dist_km}>{point_pairing_policy.max_distance_km}"
        elev_diff_m = station_ctx["elevation_diff_m"]
        if elev_diff_m is None:
            return False, "missing_station_elevation_diff"
        if abs(elev_diff_m) > point_pairing_policy.max_abs_elevation_diff_m:
            return (
                False,
                f"elevation_diff_exceeds_threshold:{abs(elev_diff_m)}>{point_pairing_policy.max_abs_elevation_diff_m}",
            )
        return True, f"point_spatial_role_threshold:{role}"

    return False, f"unsupported_location_type:{loc_type}"


def _canonical_hour_utc(ts_iso: str) -> Optional[str]:
    dt = parse_iso_timestamp(ts_iso)
    if dt is None:
        return None
    return dt.replace(minute=0, second=0, microsecond=0).isoformat()


def _pick_latest_pre_valid_forecast(
    candidates: List[Dict[str, Any]],
    *,
    require_pre_event: bool = True,
) -> Optional[Dict[str, Any]]:
    """Choose the latest forecast snapshot acquired before valid_time (avoiding post-event leakage)."""
    valid_cands = []
    for row in candidates:
        vt = parse_iso_timestamp(row.get("valid_time"))
        at = parse_iso_timestamp(row.get("acquired_at"))
        if vt is None or at is None:
            continue
        if require_pre_event and at > vt:
            continue
        valid_cands.append((at, row))
    if not valid_cands:
        return None
    valid_cands.sort(key=lambda item: item[0])
    return valid_cands[-1][1]


def compute_variable_metrics(pairs: List[Tuple[float, float]]) -> Dict[str, Any]:
    """Compute MAE, bias (forecast - obs), and RMSE from (obs, forecast) pairs; N/A if empty."""
    n = len(pairs)
    if n == 0:
        return {
            "n_paired": 0,
            "mae": "N/A",
            "bias": "N/A",
            "rmse": "N/A",
        }
    diffs = [fcst - obs for obs, fcst in pairs]
    mae = sum(abs(d) for d in diffs) / n
    bias = sum(diffs) / n
    rmse = math.sqrt(sum(d * d for d in diffs) / n)
    return {
        "n_paired": n,
        "mae": round(mae, 3),
        "bias": round(bias, 3),
        "rmse": round(rmse, 3),
    }


def evaluate_decision_outcomes(
    decisions: List[Dict[str, Any]],
    verified_outcomes: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Evaluate preserved decisions against independent verified ground-truth outcomes (GO/NO-GO).

    `verified_outcomes` maps `case_id` -> "FAVORABLE" | "UNFAVORABLE" | "UNKNOWN".
    If no verified ground truth exists, hit/miss counts explicitly remain N/A.
    """
    outcomes = verified_outcomes or {}
    total_decisions = len(decisions)
    evaluated = 0
    hits = 0
    misses = 0
    held_data = 0
    unverified = 0
    details: List[Dict[str, Any]] = []

    for dec in decisions:
        case_id = dec.get("case_id", "")
        verdict = dec.get("decision", "HOLD-DATA")
        truth = outcomes.get(case_id, "UNKNOWN")
        if verdict == "HOLD-DATA":
            held_data += 1
            outcome_label = "HELD_FOR_DATA"
        elif truth == "UNKNOWN":
            unverified += 1
            outcome_label = "UNVERIFIED_MISSING_GROUND_TRUTH"
        else:
            evaluated += 1
            is_hit = (verdict == "GO" and truth == "FAVORABLE") or (
                verdict == "NO-GO" and truth == "UNFAVORABLE"
            )
            if is_hit:
                hits += 1
                outcome_label = "HIT"
            else:
                misses += 1
                outcome_label = "MISS"
        details.append(
            {
                "decision_id": dec.get("id"),
                "case_id": case_id,
                "decided_at": dec.get("decided_at"),
                "policy_version": dec.get("policy_version"),
                "original_decision": verdict,
                "ground_truth": truth,
                "evaluation": outcome_label,
            }
        )

    hit_rate = round(100.0 * hits / evaluated, 2) if evaluated > 0 else "N/A"
    return {
        "total_preserved_decisions": total_decisions,
        "evaluated_decisions": evaluated,
        "hits": hits if evaluated > 0 else "N/A",
        "misses": misses if evaluated > 0 else "N/A",
        "hold_data_count": held_data,
        "unverified_count": unverified,
        "hit_rate_pct": hit_rate,
        "decision_records": details,
    }


def run_backtest_report(
    *,
    case_id: str,
    window_start: str,
    window_end: str,
    expected_hours: List[str],
    observations: List[Dict[str, Any]],
    forecasts: List[Dict[str, Any]],
    decisions: List[Dict[str, Any]],
    verified_outcomes: Optional[Dict[str, str]] = None,
    station_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
    require_pre_event_forecast: bool = True,
    location_station_map: Optional[Mapping[str, Iterable[str]]] = None,
    target_location: Optional[Any] = None,
    point_pairing_policy: Optional[PointPairingPolicy] = None,
) -> Dict[str, Any]:
    """Build a reproducible backtest report with strict hybrid location/station pairing."""
    expected_utc = [_canonical_hour_utc(h) for h in expected_hours]
    expected_set = {h for h in expected_utc if h is not None}
    n_expected_hours = len(expected_set)

    norm_loc_map: Dict[str, Tuple[str, ...]] = {}
    for k, sids in (location_station_map or {}).items():
        ck = _clean_str(k)
        if not ck:
            continue
        norm_loc_map[ck] = tuple(
            s for s in (_clean_str(x) for x in (sids or ())) if s is not None
        )

    target_coords, target_coords_error = _extract_target_coords(target_location, case_id)

    # Index validated OBSERVED records by (station_id, canonical_hour); fail closed on missing/mismatched case_id
    obs_by_station: Dict[str, Dict[str, Dict[str, Any]]] = {}
    missing_obs_statuses: Dict[str, int] = {}
    excluded_observations: Dict[str, int] = {}
    for row in observations:
        hr = _canonical_hour_utc(row.get("obs_time", ""))
        if hr not in expected_set:
            continue
        obs_case = _clean_str(row.get("case_id"))
        if obs_case is None:
            excluded_observations["missing_case_id"] = excluded_observations.get("missing_case_id", 0) + 1
            continue
        if obs_case != case_id:
            excluded_observations["mismatched_case_id"] = excluded_observations.get("mismatched_case_id", 0) + 1
            continue
        sid = _clean_str(row.get("station_id"))
        if sid is None:
            excluded_observations["missing_station_id"] = excluded_observations.get("missing_station_id", 0) + 1
            continue
        st_status = row.get("data_status", "UNKNOWN")
        if st_status != "OBSERVED":
            missing_obs_statuses[st_status] = missing_obs_statuses.get(st_status, 0) + 1
            continue
        obs_by_station.setdefault(sid, {})[hr] = row

    # Index forecasts by (model, canonical_location_key, canonical_hour); fail closed on missing/mismatched identifiers
    fcst_by_model_loc_hour: Dict[str, Dict[str, Dict[str, List[Dict[str, Any]]]]] = {}
    loc_identities: Dict[str, Dict[str, str]] = {}
    excluded_forecasts: Dict[str, int] = {}
    for row in forecasts:
        hr = _canonical_hour_utc(row.get("valid_time", ""))
        if hr not in expected_set:
            continue
        fcst_case = _clean_str(row.get("case_id"))
        if fcst_case is None:
            excluded_forecasts["missing_case_id"] = excluded_forecasts.get("missing_case_id", 0) + 1
            continue
        if fcst_case != case_id:
            excluded_forecasts["mismatched_case_id"] = excluded_forecasts.get("mismatched_case_id", 0) + 1
            continue
        model = _clean_str(row.get("model"))
        if model is None:
            excluded_forecasts["missing_model"] = excluded_forecasts.get("missing_model", 0) + 1
            continue
        loc_id, loc_err = derive_forecast_location_identity(
            row,
            expected_case_id=case_id,
            explicit_map_keys=norm_loc_map.keys(),
        )
        if loc_id is None:
            reason = loc_err or "invalid_location_key"
            excluded_forecasts[reason] = excluded_forecasts.get(reason, 0) + 1
            continue
        loc_key = loc_id["location_key"]
        loc_identities[loc_key] = loc_id
        fcst_by_model_loc_hour.setdefault(model, {}).setdefault(loc_key, {}).setdefault(hr, []).append(row)

    station_contexts: Dict[str, Dict[str, Any]] = {}
    for sid, obs_hours in obs_by_station.items():
        st_meta = (station_metadata or {}).get(sid, {})
        station_contexts[sid] = _resolve_station_spatial_context(
            sid, obs_hours, st_meta, target_coords
        )

    # Evaluate pre-event forecast selection and strict location/station pairing
    model_summaries: Dict[str, Any] = {}
    total_paired_samples = 0
    matched_station_ids_global: set[str] = set()

    for model, loc_map in sorted(fcst_by_model_loc_hour.items()):
        selected_by_loc: Dict[str, Dict[str, Dict[str, Any]]] = {}
        rejected_post_event_by_loc: Dict[str, int] = {}
        loc_matches_for_station: Dict[str, List[Tuple[str, str]]] = {}
        loc_exclusions: Dict[str, Dict[str, str]] = {}

        for loc_key, hour_map in sorted(loc_map.items()):
            selected_fcst: Dict[str, Dict[str, Any]] = {}
            rejected_post_event = 0
            for hr, cands in hour_map.items():
                picked = _pick_latest_pre_valid_forecast(
                    cands, require_pre_event=require_pre_event_forecast
                )
                if picked is not None:
                    selected_fcst[hr] = picked
                else:
                    rejected_post_event += 1
            selected_by_loc[loc_key] = selected_fcst
            rejected_post_event_by_loc[loc_key] = rejected_post_event

            loc_identity = loc_identities[loc_key]
            loc_exclusions[loc_key] = {}
            for sid in sorted(obs_by_station.keys()):
                allowed, reason = _evaluate_station_pairing(
                    loc_identity,
                    sid,
                    station_contexts[sid],
                    location_station_map=norm_loc_map,
                    point_pairing_policy=point_pairing_policy,
                    target_coords_error=target_coords_error,
                )
                if allowed:
                    loc_matches_for_station.setdefault(sid, []).append((loc_key, reason))
                else:
                    loc_exclusions[loc_key][sid] = reason

        # Fail closed if a single station matches multiple distinct locations under the same model
        ambiguous_sids = {
            sid for sid, matches in loc_matches_for_station.items() if len(matches) > 1
        }
        for sid in ambiguous_sids:
            matched_keys = ",".join(k for k, _ in loc_matches_for_station[sid])
            for loc_key, _ in loc_matches_for_station[sid]:
                loc_exclusions[loc_key][sid] = f"ambiguous_multiple_forecast_locations:{matched_keys}"

        by_location: Dict[str, Any] = {}
        flat_station_results: Dict[str, Any] = {}
        model_excluded_stations: Dict[str, str] = {}

        for loc_key in sorted(loc_map.keys()):
            selected_fcst = selected_by_loc[loc_key]
            loc_identity = loc_identities[loc_key]
            loc_station_results: Dict[str, Any] = {}

            for sid in sorted(obs_by_station.keys()):
                matches = loc_matches_for_station.get(sid) or []
                if len(matches) != 1 or matches[0][0] != loc_key:
                    continue
                match_rule = matches[0][1]
                obs_hours = obs_by_station[sid]
                var_pairs: Dict[str, List[Tuple[float, float]]] = {v: [] for v in PAIRABLE_NUMERIC_VARS}
                paired_hours = 0
                for hr in sorted(expected_set):
                    o_row = obs_hours.get(hr)
                    f_row = selected_fcst.get(hr)
                    if o_row is None or f_row is None:
                        continue
                    paired_hours += 1
                    o_vars = o_row.get("variables") or {}
                    f_vars = f_row.get("variables") or {}
                    for v in PAIRABLE_NUMERIC_VARS:
                        ov = o_vars.get(v)
                        fv = f_vars.get(v)
                        if ov is not None and fv is not None:
                            var_pairs[v].append((float(ov), float(fv)))
                var_metrics = {v: compute_variable_metrics(pairs) for v, pairs in var_pairs.items()}
                total_paired_samples += sum(m["n_paired"] for m in var_metrics.values())
                matched_station_ids_global.add(sid)
                s_ctx = station_contexts[sid]
                station_entry = {
                    "station_name": s_ctx["station_name"],
                    "town": s_ctx["town"],
                    "selection_role": s_ctx["selection_role"],
                    "distance_km": s_ctx["distance_km"],
                    "elevation_diff_m": s_ctx["elevation_diff_m"],
                    "forecast_location_key": loc_key,
                    "pairing_rule": match_rule,
                    "observed_hours": len(obs_hours),
                    "paired_hours": paired_hours,
                    "expected_hours": n_expected_hours,
                    "hour_coverage_pct": round(100.0 * paired_hours / n_expected_hours, 1) if n_expected_hours else "N/A",
                    "variables": var_metrics,
                }
                loc_station_results[sid] = station_entry
                flat_station_results[sid] = station_entry

            by_location[loc_key] = {
                "location_key": loc_key,
                "location_type": loc_identity["location_type"],
                "pre_event_forecast_hours": len(selected_fcst),
                "expected_hours": n_expected_hours,
                "forecast_coverage_pct": round(100.0 * len(selected_fcst) / n_expected_hours, 1) if n_expected_hours else "N/A",
                "rejected_post_event_hours": rejected_post_event_by_loc[loc_key],
                "by_station": loc_station_results,
                "excluded_stations": loc_exclusions[loc_key],
            }

        for sid in sorted(obs_by_station.keys()):
            if sid in flat_station_results:
                continue
            if sid in ambiguous_sids:
                matched_keys = ",".join(k for k, _ in loc_matches_for_station[sid])
                model_excluded_stations[sid] = f"ambiguous_multiple_forecast_locations:{matched_keys}"
            else:
                reasons = [
                    f"{lk}:{loc_exclusions[lk][sid]}"
                    for lk in sorted(loc_map.keys())
                    if sid in loc_exclusions[lk]
                ]
                model_excluded_stations[sid] = "; ".join(reasons) if reasons else "no_matching_forecast_location"

        distinct_pre_event_hours = {
            hr for loc_hours in selected_by_loc.values() for hr in loc_hours.keys()
        }
        total_rejected_post_event = sum(rejected_post_event_by_loc.values())
        model_summaries[model] = {
            "pre_event_forecast_hours": len(distinct_pre_event_hours),
            "expected_hours": n_expected_hours,
            "forecast_coverage_pct": round(100.0 * len(distinct_pre_event_hours) / n_expected_hours, 1) if n_expected_hours else "N/A",
            "rejected_post_event_hours": total_rejected_post_event,
            "by_location": by_location,
            "by_station": flat_station_results,
            "excluded_stations": model_excluded_stations,
        }

    decision_eval = evaluate_decision_outcomes(decisions, verified_outcomes)

    observed_station_hours = sum(len(h) for h in obs_by_station.values())
    matched_observed_station_hours = sum(
        len(obs_by_station[sid]) for sid in matched_station_ids_global if sid in obs_by_station
    )
    if total_paired_samples > 0 and matched_observed_station_hours >= n_expected_hours:
        report_status = "PASS"
    elif observed_station_hours > 0 or len(fcst_by_model_loc_hour) > 0:
        report_status = "PARTIAL"
    else:
        report_status = "N/A"

    missing_reasons: List[str] = []
    if observed_station_hours == 0:
        missing_reasons.append(
            "Zero validated station observations available in target window (see missing_observation_statuses / CWA publication delay)."
        )
    if not model_summaries or all(m["pre_event_forecast_hours"] == 0 for m in model_summaries.values()):
        missing_reasons.append(
            "Zero pre-event forecast snapshots persisted before valid_time (ephemeral pilot cache lost pre-event snapshots prior to WP-04)."
        )
    if (
        observed_station_hours > 0
        and any(m["pre_event_forecast_hours"] > 0 for m in model_summaries.values())
        and total_paired_samples == 0
    ):
        missing_reasons.append(
            "Zero paired forecast/observation samples after enforcing strict location/station pairing rules (see models[*].excluded_stations and pairing_policy)."
        )

    return {
        "schema": "dds.weather.backtest.v1",
        "generated_at": utc_now_iso(),
        "case_id": case_id,
        "window_start": window_start,
        "window_end": window_end,
        "expected_hours_count": n_expected_hours,
        "status": report_status,
        "require_pre_event_forecast": require_pre_event_forecast,
        "observed_station_count": len(obs_by_station),
        "observed_station_hours": observed_station_hours,
        "missing_observation_statuses": missing_obs_statuses,
        "total_paired_variable_samples": total_paired_samples,
        "missing_evidence_reasons": missing_reasons,
        "pairing_policy": {
            "township_rule": "Canonical township:<geocode>:<town_name> pairs strictly with observations where town == town_name.",
            "point_rule": "Point forecasts (case:<case_id>:...) pair via explicit location_station_map or explicit PointPairingPolicy (distance_km, abs(elevation_diff_m), allowed_station_roles); unmapped/missing identifiers fail closed.",
            "location_station_map": {k: list(v) for k, v in sorted(norm_loc_map.items())},
            "point_pairing_policy": point_pairing_policy.to_public_dict() if point_pairing_policy is not None else None,
            "target_location_configured": target_coords is not None,
            "target_elevation_m": round(target_coords["elevation_m"], 1) if target_coords is not None else None,
        },
        "excluded_observations": excluded_observations,
        "excluded_forecasts": excluded_forecasts,
        "models": model_summaries,
        "decision_evaluation": decision_eval,
        "accuracy_claim_policy": "No regional agreement or unvalidated accuracy claims are emitted; missing evidence returns explicit N/A.",
    }
