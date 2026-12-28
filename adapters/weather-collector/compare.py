"""Post-window comparison flow. Forecasts are never substituted for observations."""
from __future__ import annotations
from typing import Any, Iterable, Mapping
from backtest import run_backtest_report
from scoring import score_pairs, _station_id
from backfill import run_backfill

def _materialize_station_ids(rows, spec, observations):
    pairings = spec.get("expected_pairings") or {}
    observed_ids = {str(r.get("station_id") or r.get("source_station_id")) for r in observations
                    if r.get("station_id") or r.get("source_station_id")}
    out = []
    for row in rows:
        item = dict(row)
        if not _station_id(item):
            model_map = pairings.get(item.get("model"), {})
            candidates = model_map.get(item.get("location_key"), ())
            if not candidates and len(observed_ids) == 1:
                candidates = tuple(observed_ids)
            if len(candidates) == 1:
                item["station_id"] = str(candidates[0])
        out.append(item)
    return out

def compare_case(spec: Mapping[str, Any], snapshots: Iterable[Mapping[str, Any]], observations: list[dict[str, Any]] | None = None, *, forecast_rows: list[dict[str, Any]] | None = None, backfill_client=None, station_ids: list[str] | None = None, auto_station_ids: list[str] | None = None, include_auto_archive: bool = False) -> dict[str, Any]:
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
        scores.append(dict(score_pairs(
            rows,
            observations,
            timeliness=snap.get("timeliness", "ON_TIME"),
            target_elevation_m=resolved.get("elevation_m"),
            lapse_rate_c_per_km=spec.get("temperature_lapse_rate_c_per_km", 6.5),
        ), snapshot_id=snap.get("snapshot_id"), case_id=spec["case_id"]))
    report = None
    # When adapter rows carry WP-07 identities, preserve the authoritative pairing report.
    if spec.get("expected_hours") and all_rows and all(k in all_rows[0] for k in ("case_id", "model", "location_key", "valid_time")):
        report = run_backtest_report(case_id=spec["case_id"], window_start=spec["window_start"], window_end=spec["window_end"], expected_hours=spec.get("expected_hours", []), observations=observations, forecasts=all_rows, decisions=[], expected_models=spec.get("expected_models", []), expected_location_keys=spec.get("expected_location_keys", []), expected_pairings=spec.get("expected_pairings", {}))
    wp_failed = report is not None and report.get("status") not in ("PASS", "COMPLETE")
    result = {"status": "COMPLETE" if scores and all(x.get("status")=="COMPLETE" for x in scores) and not wp_failed else "INCOMPLETE", "scores": scores, "observations_used": len(observations), "forecast_rows_used": len(all_rows)}
    if backfill_result is not None: result["backfill"] = backfill_result
    if report is not None: result["wp07_report"] = report
    return result
