"""Post-window comparison flow. Forecasts are never substituted for observations."""
from __future__ import annotations
from typing import Any, Iterable, Mapping
from backtest import run_backtest_report
from scoring import score_pairs, _station_id, _aligned, _number
from backfill import run_backfill
from config import load_config

def _derive_verified_outcome(observations, *, paired_rows=0):
    """Derive only from paired, observed rows; cloudy/unknown evidence stays unverified."""
    if paired_rows <= 0:
        return None, "no_paired_observations"
    vals = [r.get("variables") or {} for r in observations if r.get("data_status", "OBSERVED") == "OBSERVED"]
    precip = [_number((v or {}).get("precipitation_mm")) for v in vals]
    wind = [_number((v or {}).get("wind_speed_ms")) for v in vals]
    precip = [v for v in precip if v is not None]
    wind = [v for v in wind if v is not None]
    if any(p >= 0.5 for p in precip) or any(w >= 10.0 for w in wind):
        return "UNFAVORABLE", None
    clouds = [_number((v or {}).get("cloud_cover_pct")) for v in vals]
    clouds = [v for v in clouds if v is not None]
    if not clouds:
        return None, "cloud_cover_not_observed"
    if any(c >= 65.0 for c in clouds):
        return "UNFAVORABLE", None
    if all(c <= 30.0 for c in clouds) and precip and wind:
        return "FAVORABLE", None
    return None, "cloud_cover_not_decisive"

def _explicit_outcome(outcomes, snapshot_id, case_id):
    values = outcomes or {}
    if isinstance(values.get("outcomes"), Mapping):
        values = values["outcomes"]
    value = values.get(snapshot_id, values.get(case_id)) if isinstance(values, Mapping) else None
    if value is None:
        return None, None
    normalized = str(value).upper()
    if normalized in {"FAVORABLE", "UNFAVORABLE"}:
        return normalized, None
    return None, "explicit_outcome_unrecognized"

def _materialize_station_ids(rows, spec, observations):
    pairings = spec.get("expected_pairings") or {}
    observed_ids = {str(r.get("station_id") or r.get("source_station_id")) for r in observations
                    if r.get("station_id") or r.get("source_station_id")}
    out = []
    for row in rows:
        item = dict(row)
        model_map = pairings.get(item.get("model"), {})
        has_identity = bool(item.get("model") and item.get("location_key"))
        candidates = tuple(str(x) for x in model_map.get(item.get("location_key"), ()) if str(x) in observed_ids)
        existing = _station_id(item)
        if has_identity:
            if existing and existing in candidates:
                out.append(item)
                continue
            if not existing and candidates:
                # A location explicitly paired to several observed stations is
                # represented once per station so every validated pair survives.
                for sid in candidates:
                    clone = dict(item)
                    clone["station_id"] = sid
                    out.append(clone)
                continue
            # Identified forecast rows without an expected pairing fail closed.
            item.pop("station_id", None)
            item.pop("source_station_id", None)
        out.append(item)
    return out

def compare_case(spec: Mapping[str, Any], snapshots: Iterable[Mapping[str, Any]], observations: list[dict[str, Any]] | None = None, *, forecast_rows: list[dict[str, Any]] | None = None, backfill_client=None, station_ids: list[str] | None = None, auto_station_ids: list[str] | None = None, include_auto_archive: bool = False, outcomes: Mapping[str, str] | None = None) -> dict[str, Any]:
    snaps = list(snapshots); all_rows = list(forecast_rows or [])
    for snap in snaps: all_rows.extend(snap.get("forecast_rows") or [])
    observations = list(observations or [])
    backfill_result = None
    if not observations and backfill_client is not None:
        backfill_result = run_backfill(
            backfill_client, case_id=spec["case_id"],
            window_start_iso=spec["window_start"], window_end_iso=spec["window_end"],
            manned_station_ids=list(station_ids or []),
            auto_station_ids=list(auto_station_ids or []),
            include_auto_archive=include_auto_archive,
        )
        for bundle_name in ("manned_archive", "auto_archive"):
            bundle = backfill_result.get(bundle_name) or {}
            observations.extend(r for r in bundle.get("records", []) if r.get("data_status") == "OBSERVED")
    if not observations or not all_rows:
        return {"status": "INCOMPLETE", "reason": "MISSING_OBSERVATIONS_OR_FORECASTS", "scores": [], "backfill": backfill_result} if backfill_result else {"status": "INCOMPLETE", "reason": "MISSING_OBSERVATIONS_OR_FORECASTS", "scores": []}
    scores=[]
    for snap in snaps:
        rows=_materialize_station_ids(snap.get("forecast_rows") or [], spec, observations)
        if not rows: continue
        # Fixture and adapter rows share the WP-07 variable shape; score only paired rows.
        resolved = spec.get("resolved") or {}
        cfg_lapse = load_config().temperature_lapse_rate_c_per_km
        lapse_rate = spec.get("temperature_lapse_rate_c_per_km", cfg_lapse)
        if float(lapse_rate) <= 0:
            raise ValueError("temperature_lapse_rate_c_per_km must be positive")
        score = score_pairs(
            rows,
            observations,
            timeliness=snap.get("timeliness", "ON_TIME"),
            target_elevation_m=resolved.get("elevation_m"),
            lapse_rate_c_per_km=float(lapse_rate),
        )
        outcome, reason = _explicit_outcome(outcomes, snap.get("snapshot_id"), spec["case_id"])
        if outcome is None and reason is None:
            paired_observations = [o for _f, o in _aligned(rows, observations)]
            outcome, reason = _derive_verified_outcome(
                paired_observations, paired_rows=score.get("paired_rows", 0)
            )
        score.update(snapshot_id=snap.get("snapshot_id"), case_id=spec["case_id"],
            decision_class=snap.get("decision_class") or (snap.get("decision") or {}).get("decision_class"),
            verified_outcome=outcome, unverified_reason=reason)
        scores.append(score)
    report = None
    # When adapter rows carry WP-07 identities, preserve the authoritative pairing report.
    if spec.get("expected_hours") and all_rows and all(k in all_rows[0] for k in ("case_id", "model", "location_key", "valid_time")):
        resolved = spec.get("resolved") or {}
        from config import TargetLocation
        target = TargetLocation(spec["case_id"], spec.get("place_query", "case"), resolved.get("county", ""), resolved.get("town", ""), float(resolved.get("latitude", 0)), float(resolved.get("longitude", 0)), float(resolved.get("elevation_m", 0)), "private_exact", "case_spec")
        station_metadata = {}
        for s in (spec.get("representative_stations") or []):
            if not s.get("station_id"): continue
            item=dict(s)
            if not item.get("geocode"):
                item["geocode"]=item.get("township_geocode") or item.get("town_code")
            station_metadata[str(s["station_id"])]=item
        location_station_map = {}
        for model_map in (spec.get("expected_pairings") or {}).values():
            location_station_map.update(model_map or {})
        report = run_backtest_report(case_id=spec["case_id"], window_start=spec["window_start"], window_end=spec["window_end"], expected_hours=spec.get("expected_hours", []), observations=observations, forecasts=all_rows, decisions=[], station_metadata=station_metadata, location_station_map=location_station_map, target_location=target, expected_models=spec.get("expected_models", []), expected_location_keys=spec.get("expected_location_keys", []), expected_pairings=spec.get("expected_pairings", {}))
    wp_failed = report is not None and report.get("status") not in ("PASS", "COMPLETE")
    result = {"status": "COMPLETE" if scores and all(x.get("status")=="COMPLETE" for x in scores) and not wp_failed else "INCOMPLETE", "scores": scores, "observations_used": len(observations), "forecast_rows_used": len(all_rows)}
    if backfill_result is not None: result["backfill"] = backfill_result
    if report is not None: result["wp07_report"] = report
    return result
