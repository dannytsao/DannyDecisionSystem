"""WP-07: Reproducible backtest pairing and evaluation engine.

Hard rules:
- Pair ONLY validated `data_status == 'OBSERVED'` station observations with forecasts by matching
  (case_id, valid_time, canonical forecast location/station rule, variable).
- Hybrid location/station pairing rule:
  1. CWA township forecasts: derive and preserve canonical identity `township:<geocode>:<town_name>`
     and enforce `town == town_name` PER OBSERVATION ROW/HOUR (excluding mismatched or missing-town
     rows; never resolving a single station-level town or pairing across unrelated townships).
  2. Point forecasts (`case:<case_id>:...`): require either an explicit `location_station_map` entry
     OR an explicit, configurable `PointPairingPolicy` (max distance, max |elevation_diff|, allowed
     station roles) evaluated against target coordinates/elevation and station metadata. Never invent
     thresholds silently; if neither is explicitly provided, fail closed with 0 paired stations.
  3. Direct station forecasts (`station:<station_id>`): pair ONLY with matching `station_id`.
  4. Unmapped, malformed, missing, or mismatched identifiers (`case_id`, `location_key`, `station_id`,
     `town`, coordinates/elevation, or `selection_role`) MUST fail closed.
  5. Diagnostic privacy: redact/sanitize coordinate-bearing, secret-bearing, or arbitrary unstructured
     `location_key` values across all report diagnostics while retaining deterministic safe identities.
  6. Fallback reference labeling: optional fallback reference stations (`nearest_station_reference`,
     `township_station_reference`, `synoptic_archive_reference`) are strictly opt-in, explicitly labeled,
     kept separate from validated precision-station metrics and WP-08 calibration, and never silently
     enabled or promoted to PASS.
- Never substitute forecasts or reanalysis for missing observations.
- Return "N/A" whenever paired sample count is 0; always disclose sample sizes, denominators,
  coverage percentages, and spatial/elevation mismatch between station and forecast point.
- Preserve original decision records append-only; evaluation never mutates historical decisions.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from reliability import compute_content_hash, parse_iso_timestamp, redact_secrets, utc_now_iso
from config import DEFAULT_REQUIRED_VARIABLES
from stations import haversine_km


PAIRABLE_NUMERIC_VARS = (
    "temperature_c",
    "relative_humidity_pct",
    "wind_speed_ms",
    "precipitation_mm",
)

# The required set is explicit at report time.  When callers do not provide one,
# the union of variables present in the validated input is used (never a
# variable that is merely mentioned in a model schema).

# Documented default point-forecast policy for opt-in callers (e.g., app.py / cli.py via config.py).
# `run_backtest_report()` itself never applies this silently; callers must pass a policy or mapping explicitly.
DEFAULT_POINT_PAIRING_MAX_DISTANCE_KM = 15.0
DEFAULT_POINT_PAIRING_MAX_ELEVATION_DIFF_M = 300.0
DEFAULT_POINT_PAIRING_ALLOWED_ROLES: Tuple[str, ...] = (
    "primary_elevation_match",
    "nearest_geographic_station",
    "flanking_reference",
)

ALLOWED_FALLBACK_REFERENCE_TYPES: Tuple[str, ...] = (
    "nearest_station_reference",
    "township_station_reference",
    "synoptic_archive_reference",
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_STATION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")
_SAFE_GEOCODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SAFE_CASE_ELEV_SUFFIX_RE = re.compile(r"^elev_-?\d{1,5}m$")
_SAFE_TOWN_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z_-]{1,24}$")

_DECIMAL_COORD_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d{1,3}\.\d{2,}")
_COORD_PAIR_RE = re.compile(r"-?\d{1,3}\.\d+\s*[,;/_\s]\s*-?\d{1,3}\.\d+")
_DMS_SYMBOL_RE = re.compile(r"[°′″]")
_SENSITIVE_KEYWORD_RE = re.compile(
    r"(?:^|[^a-z])(lat|lon|lng|latitude|longitude|coord|coords|gps|wgs84|address|addr|street|road|lane|poi|secret|token|apikey|api_key|password|auth)(?:$|[^a-z])",
    re.I,
)
_SENSITIVE_CJK_RE = re.compile(r"[號巷弄樓鄰]|地址|座標|經度|緯度")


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


@dataclass(frozen=True)
class FallbackStationReference:
    """Explicit, opt-in fallback reference station mapping kept strictly separate from precision metrics."""

    location_key: str
    station_id: str
    reference_type: str
    reason: str = "explicit_fallback_reference"

    def __post_init__(self) -> None:
        lk = _clean_str(self.location_key)
        sid = _clean_str(self.station_id)
        rtype = _clean_str(self.reference_type)
        reason = _clean_str(self.reason) or "explicit_fallback_reference"
        if not lk:
            raise ValueError("FallbackStationReference.location_key must be non-empty")
        if not sid:
            raise ValueError("FallbackStationReference.station_id must be non-empty")
        if rtype not in ALLOWED_FALLBACK_REFERENCE_TYPES:
            raise ValueError(
                f"Unsupported fallback reference_type '{rtype}'; allowed: {ALLOWED_FALLBACK_REFERENCE_TYPES}"
            )
        object.__setattr__(self, "location_key", lk)
        object.__setattr__(self, "station_id", sid)
        object.__setattr__(self, "reference_type", rtype)
        object.__setattr__(self, "reason", reason)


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


def _contains_sensitive_or_coords(text: str) -> bool:
    if not text:
        return False
    if redact_secrets(text) != text:
        return True
    if _DECIMAL_COORD_RE.search(text) or _COORD_PAIR_RE.search(text) or _DMS_SYMBOL_RE.search(text):
        return True
    if _SENSITIVE_KEYWORD_RE.search(text) or _SENSITIVE_CJK_RE.search(text):
        return True
    return False


def _short_fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _sanitize_token(text: str, *, allow_cjk_town: bool = False) -> str:
    """Return a safe diagnostic token, redacting coordinate/secret/arbitrary values."""
    cleaned = _clean_str(text) or ""
    if not cleaned:
        return "redacted_empty"
    if _contains_sensitive_or_coords(cleaned):
        return f"redacted:{_short_fingerprint(cleaned)}"
    if allow_cjk_town and _SAFE_TOWN_RE.match(cleaned):
        return cleaned
    if _SAFE_ID_RE.match(cleaned):
        return cleaned
    return f"redacted:{_short_fingerprint(cleaned)}"


def sanitize_location_key(raw_key: str) -> str:
    """Redact/sanitize coordinate-bearing or sensitive arbitrary location_key values.

    Preserves only strictly allowlisted, non-sensitive structured keys:
    - `station:<station_id>`
    - `township:<geocode>:<town_name>`
    - `case:<case_id>:elev_<N>m`
    Everything else is replaced with a deterministic, non-sensitive SHA-256 fingerprint identity.
    """
    cleaned = _clean_str(raw_key)
    if not cleaned:
        return "redacted_location:empty"

    if cleaned.startswith("station:"):
        parts = cleaned.split(":", 1)
        sid = _clean_str(parts[1]) if len(parts) == 2 else None
        if sid and _SAFE_STATION_ID_RE.match(sid) and not _contains_sensitive_or_coords(sid):
            return f"station:{sid}"
        return f"redacted_location:{_short_fingerprint(cleaned)}"

    if cleaned.startswith("township:"):
        parts = cleaned.split(":")
        if len(parts) == 3:
            geocode = _clean_str(parts[1])
            town_name = _clean_str(parts[2])
            if (
                geocode
                and town_name
                and _SAFE_GEOCODE_RE.match(geocode)
                and _SAFE_TOWN_RE.match(town_name)
                and not _contains_sensitive_or_coords(geocode)
                and not _contains_sensitive_or_coords(town_name)
            ):
                return f"township:{geocode}:{town_name}"
        return f"redacted_location:{_short_fingerprint(cleaned)}"

    if cleaned.startswith("case:"):
        parts = cleaned.split(":")
        if len(parts) >= 3:
            loc_case = _clean_str(parts[1])
            suffix = ":".join(p.strip() for p in parts[2:])
            if loc_case and _SAFE_ID_RE.match(loc_case) and not _contains_sensitive_or_coords(loc_case):
                if suffix and _SAFE_CASE_ELEV_SUFFIX_RE.match(suffix) and not _contains_sensitive_or_coords(suffix):
                    return f"case:{loc_case}:{suffix}"
                return f"case:{loc_case}:redacted_{_short_fingerprint(cleaned)}"
        return f"redacted_location:{_short_fingerprint(cleaned)}"

    return f"redacted_location:{_short_fingerprint(cleaned)}"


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
        return None, f"target_location_case_mismatch:{_sanitize_token(t_case)}!={_sanitize_token(expected_case_id)}"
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

    Returns both `location_key` (for exact internal lookup) and `safe_location_key` (sanitized for
    all report outputs and diagnostics).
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
                return (
                    None,
                    f"inconsistent_township_geocode:{_sanitize_token(geocode)}!={_sanitize_token(prov_geocode)}",
                )
            if prov_town is not None and prov_town != town_name:
                return (
                    None,
                    f"inconsistent_township_name:{_sanitize_token(town_name, allow_cjk_town=True)}!={_sanitize_token(prov_town, allow_cjk_town=True)}",
                )
        else:
            if not prov_geocode or not prov_town:
                return None, "missing_township_location_identifier"
            geocode = prov_geocode
            town_name = prov_town
        canonical_key = f"township:{geocode}:{town_name}"
        return {
            "location_type": "township",
            "location_key": canonical_key,
            "safe_location_key": sanitize_location_key(canonical_key),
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
        canonical_key = f"station:{sid}"
        return {
            "location_type": "station",
            "location_key": canonical_key,
            "safe_location_key": sanitize_location_key(canonical_key),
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
            return (
                None,
                f"forecast_location_case_mismatch:{_sanitize_token(loc_case)}!={_sanitize_token(expected_case_id)}",
            )
        canonical_key = f"case:{loc_case}:{suffix}"
        return {
            "location_type": "point_case",
            "location_key": canonical_key,
            "safe_location_key": sanitize_location_key(canonical_key),
            "case_id": loc_case,
        }, None

    map_keys = set(explicit_map_keys or ())
    if raw_key in map_keys:
        return {
            "location_type": "mapped_custom",
            "location_key": raw_key,
            "safe_location_key": sanitize_location_key(raw_key),
        }, None

    return None, f"unmapped_or_unsupported_location_key:{sanitize_location_key(raw_key)}"


def _filter_township_observation_rows(
    obs_hours: Mapping[str, Mapping[str, Any]],
    *,
    target_town: str,
    target_geocode: Optional[str],
    meta_town: Optional[str],
    meta_geocode: Optional[str],
) -> Tuple[Dict[str, Mapping[str, Any]], Dict[str, str]]:
    """Enforce CWA township town matching strictly per observation row/hour (fail-closed)."""
    matched_rows: Dict[str, Mapping[str, Any]] = {}
    excluded_rows: Dict[str, str] = {}
    safe_target_town = _sanitize_token(target_town, allow_cjk_town=True)
    for hr in sorted(obs_hours.keys()):
        o_row = obs_hours[hr]
        row_prov = o_row.get("provenance") if isinstance(o_row.get("provenance"), Mapping) else {}
        row_geocode = _clean_str(o_row.get("geocode")) or _clean_str(row_prov.get("geocode"))
        if target_geocode and row_geocode is None and meta_geocode is None:
            excluded_rows[hr] = "missing_authoritative_geocode"
            continue
        if target_geocode and row_geocode and row_geocode != target_geocode:
            excluded_rows[hr] = "conflicting_row_geocode"
            continue
        if target_geocode and meta_geocode and meta_geocode != target_geocode:
            excluded_rows[hr] = "conflicting_station_geocode"
            continue
        row_town = _clean_str(o_row.get("town"))
        if row_town is None:
            excluded_rows[hr] = "missing_row_town"
            continue
        if meta_town is not None and row_town != meta_town:
            excluded_rows[hr] = "conflicting_row_town"
            continue
        if row_town != target_town:
            safe_row_town = _sanitize_token(row_town, allow_cjk_town=True)
            excluded_rows[hr] = f"row_township_mismatch:{safe_row_town}!={safe_target_town}"
            continue
        matched_rows[hr] = o_row
    return matched_rows, excluded_rows


def _resolve_station_spatial_context(
    sid: str,
    obs_hours: Mapping[str, Mapping[str, Any]],
    station_meta: Mapping[str, Any],
    target_coords: Optional[Mapping[str, float]],
) -> Dict[str, Any]:
    """Resolve station metadata, role, distance_km, and elevation_diff_m without inventing values."""
    obs_towns: set[str] = set()
    obs_geocodes: set[str] = set()
    obs_role: Optional[str] = None
    obs_lat: Optional[float] = None
    obs_lon: Optional[float] = None
    obs_alt: Optional[float] = None
    obs_name: Optional[str] = None
    for hr in sorted(obs_hours.keys(), reverse=True):
        o_row = obs_hours[hr]
        if obs_name is None:
            obs_name = _clean_str(o_row.get("station_name"))
        rt = _clean_str(o_row.get("town"))
        if rt is not None:
            obs_towns.add(rt)
        row_prov = o_row.get("provenance") if isinstance(o_row.get("provenance"), Mapping) else {}
        rg = _clean_str(o_row.get("geocode")) or _clean_str(row_prov.get("geocode"))
        if rg is not None:
            obs_geocodes.add(rg)
        if obs_role is None:
            obs_role = _clean_str(o_row.get("selection_role"))
        if obs_lat is None:
            obs_lat = _to_finite_float(o_row.get("station_lat"))
        if obs_lon is None:
            obs_lon = _to_finite_float(o_row.get("station_lon"))
        if obs_alt is None:
            obs_alt = _to_finite_float(o_row.get("station_alt_m"))

    meta_town = _clean_str(station_meta.get("town"))
    meta_geocode = _clean_str(station_meta.get("geocode"))
    unique_obs_town = next(iter(obs_towns)) if len(obs_towns) == 1 else None
    display_town = unique_obs_town if unique_obs_town is not None else (meta_town if not obs_towns else None)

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
        "town": display_town,
        "meta_town": meta_town,
        "meta_geocode": meta_geocode or (next(iter(obs_geocodes)) if len(obs_geocodes) == 1 else None),
        "selection_role": resolved_role,
        "role_conflict": role_conflict,
        "distance_km": distance_km,
        "elevation_diff_m": elevation_diff_m,
    }


def _evaluate_station_pairing(
    loc_identity: Mapping[str, str],
    sid: str,
    obs_hours: Mapping[str, Mapping[str, Any]],
    station_ctx: Mapping[str, Any],
    *,
    location_station_map: Mapping[str, Tuple[str, ...]],
    point_pairing_policy: Optional[PointPairingPolicy],
    target_coords_error: Optional[str],
) -> Tuple[bool, str, Dict[str, Mapping[str, Any]], Dict[str, str]]:
    """Decide whether station `sid` (and which observation rows) may pair with `loc_identity`.

    Returns `(allowed, rule_or_exclusion_reason, eligible_obs_hours, excluded_row_hours)`.
    """
    loc_type = loc_identity["location_type"]
    loc_key = loc_identity["location_key"]
    safe_loc_key = loc_identity["safe_location_key"]

    if loc_type == "township":
        target_town = loc_identity["town_name"]
        matched_rows, excluded_rows = _filter_township_observation_rows(
            obs_hours,
            target_town=target_town,
            target_geocode=loc_identity.get("geocode"),
            meta_town=station_ctx["meta_town"],
            meta_geocode=station_ctx.get("meta_geocode"),
        )
        if not matched_rows:
            unique_reasons = sorted(set(excluded_rows.values()))
            summary_reason = "; ".join(unique_reasons) if unique_reasons else "missing_row_town"
            return False, summary_reason, {}, excluded_rows
        return True, f"township_exact_match:{safe_loc_key}", matched_rows, excluded_rows

    if loc_type == "station":
        expected_sid = loc_identity["station_id"]
        if sid != expected_sid:
            return False, f"station_id_mismatch:{sid}!={expected_sid}", {}, {}
        return True, f"station_exact_match:{expected_sid}", dict(obs_hours), {}

    if loc_type == "mapped_custom":
        allowed = location_station_map.get(loc_key)
        if not allowed:
            return False, "unmapped_location_key", {}, {}
        if sid not in allowed:
            return False, f"station_not_in_location_map:{safe_loc_key}", {}, {}
        return True, f"explicit_location_station_map:{safe_loc_key}", dict(obs_hours), {}

    if loc_type == "point_case":
        # 1. Explicit station/location mapping takes precedence when configured for this location_key.
        if loc_key in location_station_map:
            allowed = location_station_map[loc_key]
            if not allowed:
                return False, f"empty_location_station_map:{safe_loc_key}", {}, {}
            if sid not in allowed:
                return False, f"station_not_in_location_map:{safe_loc_key}", {}, {}
            return True, f"explicit_location_station_map:{safe_loc_key}", dict(obs_hours), {}

        # 2. Otherwise require an explicit, configurable PointPairingPolicy (no silent invented thresholds).
        if point_pairing_policy is None:
            return False, "unmapped_point_forecast_no_explicit_policy", {}, {}
        if target_coords_error is not None:
            return False, target_coords_error, {}, {}
        if station_ctx["role_conflict"]:
            return False, "conflicting_station_role", {}, {}
        role = station_ctx["selection_role"]
        if not role:
            return False, "missing_station_role", {}, {}
        if role not in point_pairing_policy.allowed_station_roles:
            return False, f"disallowed_station_role:{role}", {}, {}
        dist_km = station_ctx["distance_km"]
        if dist_km is None:
            return False, "missing_station_distance", {}, {}
        if dist_km > point_pairing_policy.max_distance_km:
            return False, f"distance_exceeds_threshold:{dist_km}>{point_pairing_policy.max_distance_km}", {}, {}
        elev_diff_m = station_ctx["elevation_diff_m"]
        if elev_diff_m is None:
            return False, "missing_station_elevation_diff", {}, {}
        if abs(elev_diff_m) > point_pairing_policy.max_abs_elevation_diff_m:
            return (
                False,
                f"elevation_diff_exceeds_threshold:{abs(elev_diff_m)}>{point_pairing_policy.max_abs_elevation_diff_m}",
                {},
                {},
            )
        return True, f"point_spatial_role_threshold:{role}", dict(obs_hours), {}

    return False, f"unsupported_location_type:{loc_type}", {}, {}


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


def _decision_snapshot_evidence(
    decisions: List[Dict[str, Any]], forecasts: List[Dict[str, Any]], expected_set: set[str], case_id: str
) -> List[Dict[str, Any]]:
    """Record the immutable pre-decision snapshot boundary for each decision."""
    out: List[Dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for dec in decisions:
        if dec.get("case_id") != case_id:
            continue
        decided_at = parse_iso_timestamp(dec.get("decided_at"))
        case_id = dec.get("case_id")
        selected: Dict[str, Any] = {}
        rejected_after = 0
        duplicate_id = dec.get("id") in seen_ids
        invalid_decision = decided_at is None or dec.get("id") is None or duplicate_id
        seen_ids.add(dec.get("id"))
        if invalid_decision:
            out.append({"decision_id": dec.get("id"), "case_id": case_id, "decided_at": dec.get("decided_at"),
                        "invalid_decided_at": decided_at is None, "invalid_decision_id": dec.get("id") is None or duplicate_id,
                        "selected_snapshot_count": 0, "selected_acquired_at": [], "rejected_after_decision_count": 0,
                        "rule": "acquired_at <= decided_at and acquired_at <= valid_time"})
            continue
        for row in forecasts:
            at = parse_iso_timestamp(row.get("acquired_at"))
            vt = parse_iso_timestamp(row.get("valid_time"))
            if row.get("case_id") != case_id or at is None or vt is None or at > vt:
                continue
            if decided_at is not None and at > decided_at:
                rejected_after += 1
                continue
            valid_hour = _canonical_hour_utc(row.get("valid_time", "")) or "invalid"
            if valid_hour not in expected_set:
                continue
            key = ":".join((str(row.get("model") or ""), str(row.get("location_key") or ""), valid_hour))
            prev = selected.get(key)
            if prev is None or at > prev:
                selected[key] = at
        out.append({
            "decision_id": dec.get("id"),
            "case_id": dec.get("case_id"),
            "decided_at": dec.get("decided_at"),
            "invalid_decided_at": decided_at is None,
            "selected_snapshot_count": len(selected),
            "selected_acquired_at": [t.isoformat() for t in sorted(selected.values())],
            "rejected_after_decision_count": rejected_after,
            "rule": "acquired_at <= decided_at and acquired_at <= valid_time",
        })
    return out


def compute_variable_metrics(pairs: List[Tuple[float, float]], *, n_expected: int = 0) -> Dict[str, Any]:
    """Compute MAE, bias (forecast - obs), and RMSE from (obs, forecast) pairs; N/A if empty."""
    n = len(pairs)
    if n == 0:
        return {
            "n_expected": n_expected,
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
        "n_expected": n_expected,
        "n_paired": n,
        "mae": round(mae, 3),
        "bias": round(bias, 3),
        "rmse": round(rmse, 3),
    }


def evaluate_decision_outcomes(
    decisions: List[Dict[str, Any]],
    verified_outcomes: Optional[Dict[str, str]] = None,
    window_start: Optional[str] = None,
    case_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate preserved decisions against independent verified ground-truth outcomes (GO/NO-GO).

    `verified_outcomes` maps `case_id` -> "FAVORABLE" | "UNFAVORABLE" | "UNKNOWN".
    If no verified ground truth exists, hit/miss counts explicitly remain N/A.
    """
    outcomes = verified_outcomes or {}
    scoped_decisions = [dec for dec in decisions if case_id is None or dec.get("case_id") == case_id]
    total_decisions = len(scoped_decisions)
    evaluated = 0
    hits = 0
    misses = 0
    held_data = 0
    unverified = 0
    details: List[Dict[str, Any]] = []

    for dec in scoped_decisions:
        case_id = dec.get("case_id", "")
        decided_dt = parse_iso_timestamp(dec.get("decided_at"))
        window_start_dt = parse_iso_timestamp(window_start) if window_start else None
        hash_basis = {"case_id": dec.get("case_id"), "policy_version": dec.get("policy_version"),
                      "decided_at": dec.get("decided_at"), "window_start": dec.get("window_start"),
                      "window_end": dec.get("window_end"), "decision": dec.get("decision"),
                      "confidence": dec.get("confidence"), "disagreement_flag": bool(dec.get("disagreement_flag", False)),
                      "evidence_refs": dec.get("evidence_refs", {})}
        hash_valid = bool(dec.get("content_hash")) and compute_content_hash(hash_basis) == dec.get("content_hash")
        original = bool(hash_valid and decided_dt and window_start_dt and decided_dt <= window_start_dt)
        verdict = dec.get("decision", "HOLD-DATA")
        truth = outcomes.get(case_id, "UNKNOWN")
        if not original:
            unverified += 1
            outcome_label = "RETROSPECTIVE_ORIGINAL_UNAVAILABLE" if decided_dt else "INVALID_OR_MISSING_DECISION_TIMESTAMP"
        elif verdict == "HOLD-DATA":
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
                "content_hash": dec.get("content_hash"),
                "record_type": "original_immutable" if original else ("retrospective" if decided_dt else "unknown"),
                "retrospective": not original,
                "content_hash_valid": hash_valid,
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


def _normalize_fallback_references(
    fallback_references: Optional[Iterable[Union[FallbackStationReference, Mapping[str, Any]]]],
) -> List[FallbackStationReference]:
    out: List[FallbackStationReference] = []
    for item in fallback_references or ():
        if isinstance(item, FallbackStationReference):
            out.append(item)
        elif isinstance(item, Mapping):
            out.append(
                FallbackStationReference(
                    location_key=str(item.get("location_key") or ""),
                    station_id=str(item.get("station_id") or ""),
                    reference_type=str(item.get("reference_type") or ""),
                    reason=str(item.get("reason") or "explicit_fallback_reference"),
                )
            )
        else:
            raise TypeError("fallback_references items must be FallbackStationReference or Mapping")
    return out


def _compute_station_pair_metrics(
    *,
    obs_hours: Mapping[str, Mapping[str, Any]],
    selected_fcst: Mapping[str, Mapping[str, Any]],
    expected_set: set[str],
    required_variables: Tuple[str, ...],
) -> Tuple[int, int, Dict[str, Dict[str, Any]], int]:
    var_pairs: Dict[str, List[Tuple[float, float]]] = {v: [] for v in PAIRABLE_NUMERIC_VARS}
    paired_hours = 0
    paired_hours_with_variables = 0
    for hr in sorted(expected_set):
        o_row = obs_hours.get(hr)
        f_row = selected_fcst.get(hr)
        if o_row is None or f_row is None:
            continue
        paired_hours += 1
        o_vars = o_row.get("variables") or {}
        f_vars = f_row.get("variables") or {}
        hour_pairs: set[str] = set()
        for v in PAIRABLE_NUMERIC_VARS:
            ov = o_vars.get(v)
            fv = f_vars.get(v)
            on = _to_finite_float(ov)
            fn = _to_finite_float(fv)
            if on is not None and fn is not None:
                var_pairs[v].append((on, fn))
                hour_pairs.add(v)
        if required_variables and all(v in hour_pairs for v in required_variables):
            paired_hours_with_variables += 1
    var_metrics = {v: compute_variable_metrics(pairs, n_expected=len(expected_set)) for v, pairs in var_pairs.items()}
    paired_var_samples = sum(m["n_paired"] for m in var_metrics.values())
    return paired_hours, paired_hours_with_variables, var_metrics, paired_var_samples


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
    fallback_references: Optional[Iterable[Union[FallbackStationReference, Mapping[str, Any]]]] = None,
    expected_station_ids: Optional[Iterable[str]] = None,
    expected_models: Optional[Iterable[str]] = None,
    expected_location_keys: Optional[Iterable[str]] = None,
    expected_pairings: Optional[Mapping[str, Mapping[str, Iterable[str]]]] = None,
    required_variables: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Build a reproducible backtest report with strict hybrid location/station pairing."""
    expected_utc = [_canonical_hour_utc(h) for h in expected_hours]
    expected_set = {h for h in expected_utc if h is not None}
    n_expected_hours = len(expected_set)
    if required_variables is None:
        required_var_set = tuple(DEFAULT_REQUIRED_VARIABLES)
    else:
        required_var_set = tuple(v for v in required_variables if v in PAIRABLE_NUMERIC_VARS)

    norm_loc_map: Dict[str, Tuple[str, ...]] = {}
    safe_loc_map_public: Dict[str, List[str]] = {}
    for k, sids in (location_station_map or {}).items():
        ck = _clean_str(k)
        if not ck:
            continue
        cleaned_sids = tuple(
            s for s in (_clean_str(x) for x in (sids or ())) if s is not None
        )
        norm_loc_map[ck] = cleaned_sids
        safe_loc_map_public[sanitize_location_key(ck)] = list(cleaned_sids)

    norm_fallback_refs = _normalize_fallback_references(fallback_references)
    fallback_by_loc_station: Dict[str, Dict[str, FallbackStationReference]] = {}
    for ref in norm_fallback_refs:
        fallback_by_loc_station.setdefault(ref.location_key, {})[ref.station_id] = ref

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
    total_fallback_paired_samples = 0
    fallback_station_ids_global: set[str] = set()
    fallback_reference_types_used: set[str] = set()

    for model, loc_map in sorted(fcst_by_model_loc_hour.items()):
        selected_by_loc: Dict[str, Dict[str, Dict[str, Any]]] = {}
        rejected_post_event_by_loc: Dict[str, int] = {}
        loc_matches_for_station: Dict[
            str, List[Tuple[str, str, Dict[str, Mapping[str, Any]], Dict[str, str]]]
        ] = {}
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
                allowed, reason, eligible_obs_hours, excluded_row_hours = _evaluate_station_pairing(
                    loc_identity,
                    sid,
                    obs_by_station[sid],
                    station_contexts[sid],
                    location_station_map=norm_loc_map,
                    point_pairing_policy=point_pairing_policy,
                    target_coords_error=target_coords_error,
                )
                if allowed:
                    loc_matches_for_station.setdefault(sid, []).append(
                        (loc_key, reason, eligible_obs_hours, excluded_row_hours)
                    )
                else:
                    loc_exclusions[loc_key][sid] = reason

        # Fail closed if a single station matches multiple distinct locations under the same model
        ambiguous_sids = {
            sid for sid, matches in loc_matches_for_station.items() if len(matches) > 1
        }
        for sid in ambiguous_sids:
            safe_matched_keys = ",".join(
                loc_identities[k]["safe_location_key"] for k, _, _, _ in loc_matches_for_station[sid]
            )
            for loc_key, _, _, _ in loc_matches_for_station[sid]:
                loc_exclusions[loc_key][sid] = f"ambiguous_multiple_forecast_locations:{safe_matched_keys}"

        by_location: Dict[str, Any] = {}
        flat_station_results: Dict[str, Any] = {}
        flat_fallback_results: Dict[str, Any] = {}
        model_excluded_stations: Dict[str, str] = {}

        for loc_key in sorted(loc_map.keys()):
            selected_fcst = selected_by_loc[loc_key]
            loc_identity = loc_identities[loc_key]
            safe_loc_key = loc_identity["safe_location_key"]
            loc_station_results: Dict[str, Any] = {}
            loc_fallback_results: Dict[str, Any] = {}

            for sid in sorted(obs_by_station.keys()):
                matches = loc_matches_for_station.get(sid) or []
                if len(matches) != 1 or matches[0][0] != loc_key:
                    continue
                _, match_rule, eligible_obs_hours, excluded_row_hours = matches[0]
                paired_hours, paired_hours_with_variables, var_metrics, paired_var_samples = _compute_station_pair_metrics(
                    obs_hours=eligible_obs_hours,
                    selected_fcst=selected_fcst,
                    expected_set=expected_set,
                    required_variables=required_var_set,
                )
                total_paired_samples += paired_var_samples
                s_ctx = station_contexts[sid]
                validated_ref_type = (
                    "validated_township_match"
                    if loc_identity["location_type"] == "township"
                    else (
                        "validated_station_exact"
                        if loc_identity["location_type"] == "station"
                        else "validated_precision_station"
                    )
                )
                station_entry = {
                    "station_name": s_ctx["station_name"],
                    "town": loc_identity["town_name"] if loc_identity["location_type"] == "township" else s_ctx["town"],
                    "selection_role": s_ctx["selection_role"],
                    "distance_km": s_ctx["distance_km"],
                    "elevation_diff_m": s_ctx["elevation_diff_m"],
                    "forecast_location_key": safe_loc_key,
                    "pairing_rule": match_rule,
                    "reference_type": validated_ref_type,
                    "is_fallback_reference": False,
                    "included_in_precision_metrics": True,
                    "observed_hours": len(eligible_obs_hours),
                    "paired_hours": paired_hours,
                    "paired_hours_with_variables": paired_hours_with_variables,
                    "expected_hours": n_expected_hours,
                    "hour_coverage_pct": round(100.0 * paired_hours / n_expected_hours, 1) if n_expected_hours else "N/A",
                    "excluded_row_hours": excluded_row_hours,
                    "variables": var_metrics,
                }
                loc_station_results[sid] = station_entry
                flat_station_results[sid] = station_entry

            # Optional explicit fallback reference stations: strictly separate from precision metrics & WP-08 calibration
            configured_fallbacks = fallback_by_loc_station.get(loc_key) or {}
            for sid, ref in sorted(configured_fallbacks.items()):
                if sid not in obs_by_station or sid in loc_station_results or sid in flat_station_results:
                    continue
                if loc_identity["location_type"] == "township":
                    # Even for fallback references, never cross township boundaries on CWA township forecasts
                    fb_obs_hours, fb_excluded_rows = _filter_township_observation_rows(
                        obs_by_station[sid],
                        target_town=loc_identity["town_name"],
                        target_geocode=loc_identity.get("geocode"),
                        meta_town=station_contexts[sid]["meta_town"],
                        meta_geocode=station_contexts[sid].get("meta_geocode"),
                    )
                    if not fb_obs_hours:
                        continue
                else:
                    fb_obs_hours = obs_by_station[sid]
                    fb_excluded_rows = {}

                fb_paired_hours, fb_paired_hours_with_vars, fb_var_metrics, fb_paired_samples = _compute_station_pair_metrics(
                    obs_hours=fb_obs_hours,
                    selected_fcst=selected_fcst,
                    expected_set=expected_set,
                    required_variables=required_var_set,
                )
                total_fallback_paired_samples += fb_paired_samples
                fallback_station_ids_global.add(sid)
                fallback_reference_types_used.add(ref.reference_type)
                s_ctx = station_contexts[sid]
                fb_entry = {
                    "station_name": s_ctx["station_name"],
                    "town": s_ctx["town"],
                    "selection_role": s_ctx["selection_role"],
                    "distance_km": s_ctx["distance_km"],
                    "elevation_diff_m": s_ctx["elevation_diff_m"],
                    "forecast_location_key": safe_loc_key,
                    "reference_type": ref.reference_type,
                    "fallback_reason": ref.reason,
                    "is_fallback_reference": True,
                    "included_in_precision_metrics": False,
                    "eligible_for_wp08_calibration": False,
                    "observed_hours": len(fb_obs_hours),
                    "paired_hours": fb_paired_hours,
                    "paired_hours_with_variables": fb_paired_hours_with_vars,
                    "expected_hours": n_expected_hours,
                    "hour_coverage_pct": round(100.0 * fb_paired_hours / n_expected_hours, 1) if n_expected_hours else "N/A",
                    "excluded_row_hours": fb_excluded_rows,
                    "variables": fb_var_metrics,
                }
                loc_fallback_results[sid] = fb_entry
                if sid not in flat_fallback_results:
                    flat_fallback_results[sid] = fb_entry

            by_location[safe_loc_key] = {
                "location_key": safe_loc_key,
                "location_type": loc_identity["location_type"],
                "pre_event_forecast_hours": len(selected_fcst),
                "expected_hours": n_expected_hours,
                "forecast_coverage_pct": round(100.0 * len(selected_fcst) / n_expected_hours, 1) if n_expected_hours else "N/A",
                "rejected_post_event_hours": rejected_post_event_by_loc[loc_key],
                "by_station": loc_station_results,
                "fallback_reference_by_station": loc_fallback_results,
                "excluded_stations": loc_exclusions[loc_key],
            }

        for sid in sorted(obs_by_station.keys()):
            if sid in flat_station_results:
                continue
            if sid in ambiguous_sids:
                safe_matched_keys = ",".join(
                    loc_identities[k]["safe_location_key"] for k, _, _, _ in loc_matches_for_station[sid]
                )
                model_excluded_stations[sid] = f"ambiguous_multiple_forecast_locations:{safe_matched_keys}"
            else:
                reasons = [
                    f"{loc_identities[lk]['safe_location_key']}:{loc_exclusions[lk][sid]}"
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
            "fallback_reference_by_station": flat_fallback_results,
            "excluded_stations": model_excluded_stations,
        }

    decision_eval = evaluate_decision_outcomes(
        decisions, verified_outcomes, window_start=window_start, case_id=case_id
    )

    observed_station_hours = sum(len(h) for h in obs_by_station.values())

    # Strict WP-07 PASS gate: withhold PASS whenever forecast/observation/paired-variable coverage is partial
    # or any required paired hour is missing for any evaluated (model, location, matched_station).
    pass_gate_failures: List[str] = []
    evaluated_model_locations = 0
    evaluated_station_pairs = 0
    full_coverage_station_pairs = 0

    if n_expected_hours == 0:
        pass_gate_failures.append("empty_expected_window:0_hours")
    if observed_station_hours == 0:
        pass_gate_failures.append("zero_validated_observations")
    expected_station_set = {str(s) for s in (expected_station_ids or ()) if str(s)}
    expected_model_set = {str(m) for m in (expected_models or ()) if str(m)}
    expected_location_set = {
        sanitize_location_key(str(k)) for k in (expected_location_keys or ()) if str(k)
    }
    expected_pairing_scopes: Dict[str, Dict[str, Tuple[str, ...]]] = {}
    for pair_model, pair_locations in (expected_pairings or {}).items():
        model_key = str(pair_model)
        scope: Dict[str, Tuple[str, ...]] = {}
        for pair_location, pair_stations in (pair_locations or {}).items():
            station_values = (pair_stations,) if isinstance(pair_stations, str) else (pair_stations or ())
            scope[sanitize_location_key(str(pair_location))] = tuple(str(s) for s in station_values if str(s))
        expected_pairing_scopes[model_key] = scope
    if expected_models is None or not expected_model_set:
        pass_gate_failures.append("missing_expected_model_set")
    if expected_location_keys is None or not expected_location_set:
        pass_gate_failures.append("missing_expected_location_set")
    if not expected_pairing_scopes and not expected_station_set:
        pass_gate_failures.append("missing_expected_pairing_scope:all")
        pass_gate_failures.append("missing_expected_station_set")
    declared_pair_models = set(expected_pairing_scopes)
    declared_pair_locations = {location for scope in expected_pairing_scopes.values() for location in scope}
    for expected_model in sorted(expected_model_set - declared_pair_models):
        missing_locations = sorted(expected_location_set - declared_pair_locations)
        if missing_locations:
            for missing_location in missing_locations:
                pass_gate_failures.append(f"missing_expected_pairing:{_sanitize_token(expected_model)}:{missing_location}")
        else:
            pass_gate_failures.append(f"missing_expected_pairing:{_sanitize_token(expected_model)}:all")
    for expected_location in sorted(expected_location_set - declared_pair_locations):
        for expected_model in sorted(expected_model_set):
            pass_gate_failures.append(f"missing_expected_pairing:{_sanitize_token(expected_model)}:{expected_location}")
    for unexpected_model in sorted(declared_pair_models - expected_model_set):
        pass_gate_failures.append(f"unexpected_expected_pairing_model:{_sanitize_token(unexpected_model)}")
    for pair_model, pair_locations in sorted(expected_pairing_scopes.items()):
        for pair_location in sorted(set(pair_locations) - expected_location_set):
            pass_gate_failures.append(
                f"unexpected_expected_pairing_location:{_sanitize_token(pair_model)}:{pair_location}"
            )
        if not pair_locations:
            pass_gate_failures.append(f"missing_expected_pairing_scope:{_sanitize_token(pair_model)}")
        for pair_location, pair_stations in pair_locations.items():
            if not pair_stations:
                pass_gate_failures.append(
                    f"missing_expected_pairing_scope:{_sanitize_token(pair_model)}:{pair_location}"
                )
    if not model_summaries:
        pass_gate_failures.append("zero_evaluated_forecast_models")

    for missing_model in sorted(expected_model_set - set(model_summaries)):
        pass_gate_failures.append(f"missing_expected_model:{_sanitize_token(missing_model)}")
    observed_station_set = set(obs_by_station)
    for missing_station in sorted(expected_station_set - observed_station_set):
        pass_gate_failures.append(f"missing_expected_station:{_sanitize_token(missing_station)}")
    observed_location_set = {
        sanitize_location_key(k) for k in loc_identities
    }
    for missing_location in sorted(expected_location_set - observed_location_set):
        pass_gate_failures.append(f"missing_expected_location:{missing_location}")

    for pair_model, pair_locations in sorted(expected_pairing_scopes.items()):
        model_summary = model_summaries.get(pair_model) or {}
        model_locations = model_summary.get("by_location") or {}
        for pair_location in sorted(pair_locations):
            if pair_location not in model_locations:
                pass_gate_failures.append(f"missing_expected_pairing:{_sanitize_token(pair_model)}:{pair_location}")

    for model_name, m_summary in sorted(model_summaries.items()):
        for safe_loc_key, loc_summary in sorted((m_summary.get("by_location") or {}).items()):
            evaluated_model_locations += 1
            fcst_hrs = loc_summary["pre_event_forecast_hours"]
            if fcst_hrs < n_expected_hours:
                pass_gate_failures.append(
                    f"insufficient_forecast_coverage:{model_name}:{safe_loc_key}:{fcst_hrs}/{n_expected_hours}"
                )
            matched_stations = loc_summary.get("by_station") or {}
            if not matched_stations:
                pass_gate_failures.append(f"no_matched_stations:{model_name}:{safe_loc_key}")
            pair_required = set(expected_pairing_scopes.get(model_name, {}).get(safe_loc_key, ()))
            required_for_scope = pair_required or expected_station_set
            for required_sid in sorted(required_for_scope):
                if required_sid not in matched_stations:
                    pass_gate_failures.append(
                        f"expected_station_not_matched:{model_name}:{safe_loc_key}:{_sanitize_token(required_sid)}"
                    )
            for sid, st_entry in sorted(matched_stations.items()):
                evaluated_station_pairs += 1
                obs_hrs = st_entry["observed_hours"]
                paired_hrs = st_entry["paired_hours"]
                paired_var_hrs = st_entry["paired_hours_with_variables"]
                station_full = True
                if obs_hrs < n_expected_hours:
                    station_full = False
                    pass_gate_failures.append(
                        f"insufficient_observation_coverage:{model_name}:{safe_loc_key}:{sid}:{obs_hrs}/{n_expected_hours}"
                    )
                if paired_hrs < n_expected_hours:
                    station_full = False
                    pass_gate_failures.append(
                        f"insufficient_paired_hours:{model_name}:{safe_loc_key}:{sid}:{paired_hrs}/{n_expected_hours}"
                    )
                if paired_var_hrs < n_expected_hours:
                    station_full = False
                    pass_gate_failures.append(
                        f"insufficient_paired_variable_hours:{model_name}:{safe_loc_key}:{sid}:{paired_var_hrs}/{n_expected_hours}"
                    )
                if station_full and fcst_hrs == n_expected_hours:
                    full_coverage_station_pairs += 1

    if evaluated_station_pairs == 0 and model_summaries and observed_station_hours > 0:
        pass_gate_failures.append("zero_validated_station_pairs")

    pass_gate_passed = (
        n_expected_hours > 0
        and total_paired_samples > 0
        and evaluated_model_locations > 0
        and evaluated_station_pairs > 0
        and not pass_gate_failures
    )

    if pass_gate_passed:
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
    if report_status == "PARTIAL" and pass_gate_failures:
        missing_reasons.append(
            "PASS withheld due to partial forecast/observation coverage or missing required paired hours (see pass_gate.failure_reasons)."
        )

    decision_scoring: Dict[str, Any] = {"status": "N/A", "by_decision": {}}
    seen_decision_ids: set[Any] = set()
    for decision in decisions:
        if decision.get("case_id") != case_id:
            continue
        decision_id = decision.get("id")
        duplicate_id = decision_id in seen_decision_ids
        seen_decision_ids.add(decision_id)
        decision_key = str(decision_id)
        if decision_key in decision_scoring["by_decision"]:
            suffix = 2
            while f"{decision_key}#duplicate-{suffix}" in decision_scoring["by_decision"]:
                suffix += 1
            decision_key = f"{decision_key}#duplicate-{suffix}"
        cutoff = parse_iso_timestamp(decision.get("decided_at"))
        if cutoff is None or decision_id is None or duplicate_id:
            decision_scoring["by_decision"][decision_key] = {
                "decision_id": decision_id, "cutoff_decided_at": decision.get("decided_at"),
                "invalid_decided_at": cutoff is None, "invalid_decision_id": decision_id is None or duplicate_id,
                "status": "INVALID_DECISION_RECORD", "models": {},
            }
            continue
        pre_decision_forecasts = []
        for row in forecasts:
            at = parse_iso_timestamp(row.get("acquired_at")); vt = parse_iso_timestamp(row.get("valid_time"))
            if row.get("case_id") == decision.get("case_id") and at is not None and vt is not None and at <= cutoff and at <= vt:
                pre_decision_forecasts.append(row)
        snap = run_backtest_report(
            case_id=decision.get("case_id") or case_id, window_start=window_start, window_end=window_end,
            expected_hours=expected_hours, observations=observations, forecasts=pre_decision_forecasts, decisions=[],
            station_metadata=station_metadata, require_pre_event_forecast=require_pre_event_forecast,
            location_station_map=location_station_map, target_location=target_location,
            point_pairing_policy=point_pairing_policy, fallback_references=fallback_references,
            expected_station_ids=expected_station_set, expected_models=expected_model_set,
            expected_location_keys=expected_location_set, required_variables=required_var_set,
            expected_pairings=expected_pairings,
        )
        decision_scoring["by_decision"][decision_key] = {
            "decision_id": decision_id, "cutoff_decided_at": decision.get("decided_at"),
            "original_content_hash": decision.get("content_hash"), "record_type": "retrospective_scoring",
            "invalid_decided_at": False, "status": snap["status"], "models": snap["models"], "pass_gate": snap["pass_gate"],
        }
    if decision_scoring["by_decision"]:
        decision_scoring["status"] = "PARTIAL" if any(
            item.get("invalid_decided_at") or item.get("status") != "PASS"
            for item in decision_scoring["by_decision"].values()
        ) else "PASS"

    return {
        "schema": "dds.weather.backtest.v1",
        "generated_at": utc_now_iso(),
        "case_id": case_id,
        "window_start": window_start,
        "window_end": window_end,
        "expected_hours_count": n_expected_hours,
        "status": report_status,
        "pass_gate": {
            "passed": pass_gate_passed,
            "status": report_status,
            "required_paired_hours_per_station": n_expected_hours,
            "min_required_coverage_pct": 100.0,
            "evaluated_model_location_count": evaluated_model_locations,
            "evaluated_station_pair_count": evaluated_station_pairs,
            "full_coverage_station_pair_count": full_coverage_station_pairs,
            "failure_reasons": pass_gate_failures,
            "policy": (
                "PASS requires 100% pre-event forecast coverage and 100% paired observation/variable-hour coverage "
                "(observed_hours == paired_hours == paired_hours_with_variables == expected_hours > 0) for every "
                "evaluated model/location and matched precision station; partial coverage or missing required paired "
                "hours withholds PASS and emits PARTIAL with explicit failure_reasons."
            ),
        },
        "require_pre_event_forecast": require_pre_event_forecast,
        "required_variables": list(required_var_set),
        "expected_sets": {
            "stations": sorted(expected_station_set),
            "models": sorted(expected_model_set),
            "locations": sorted(expected_location_set),
            "pairings": {
                str(model): {sanitize_location_key(str(loc)): sorted(str(s) for s in stations)
                             for loc, stations in locations.items()}
                for model, locations in (expected_pairings or {}).items()
            },
        },
        "observed_station_count": len(obs_by_station),
        "observed_station_hours": observed_station_hours,
        "missing_observation_statuses": missing_obs_statuses,
        "total_paired_variable_samples": total_paired_samples,
        "missing_evidence_reasons": missing_reasons,
        "pairing_policy": {
            "township_rule": "Canonical township:<geocode>:<town_name> enforces town == town_name strictly per observation row/hour; missing or mismatched rows are excluded.",
            "point_rule": "Point forecasts (case:<case_id>:...) pair via explicit location_station_map or explicit PointPairingPolicy (distance_km, abs(elevation_diff_m), allowed_station_roles); unmapped/missing identifiers fail closed.",
            "location_station_map": dict(sorted(safe_loc_map_public.items())),
            "point_pairing_policy": point_pairing_policy.to_public_dict() if point_pairing_policy is not None else None,
            "target_location_configured": target_coords is not None,
            "target_elevation_m": round(target_coords["elevation_m"], 1) if target_coords is not None else None,
        },
        "fallback_reference_summary": {
            "enabled": bool(norm_fallback_refs),
            "fallback_station_count": len(fallback_station_ids_global),
            "fallback_paired_variable_samples": total_fallback_paired_samples,
            "reference_types_used": sorted(fallback_reference_types_used),
            "included_in_precision_metrics": False,
            "eligible_for_wp08_calibration": False,
            "promotion_policy": "Fallback reference stations are strictly opt-in diagnostic references; never merged into validated precision-station metrics, never promote status to PASS, and never eligible for WP-08 calibration.",
        },
        "excluded_observations": excluded_observations,
        "excluded_forecasts": excluded_forecasts,
        "models": model_summaries,
        "decision_evaluation": decision_eval,
        "decision_snapshot_evidence": _decision_snapshot_evidence(decisions, forecasts, expected_set, case_id),
        "decision_snapshot_scoring": decision_scoring,
        "accuracy_claim_policy": "No regional agreement or unvalidated accuracy claims are emitted; missing evidence returns explicit N/A.",
    }
