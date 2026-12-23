"""Post-window comparison flow. Forecasts are never substituted for observations."""
from __future__ import annotations
from typing import Any, Iterable, Mapping
from backtest import run_backtest_report
from scoring import score_pairs

def compare_case(spec: Mapping[str, Any], snapshots: Iterable[Mapping[str, Any]], observations: list[dict[str, Any]], *, forecast_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    snaps = list(snapshots); all_rows = list(forecast_rows or [])
    for snap in snaps: all_rows.extend(snap.get("forecast_rows") or [])
    if not observations or not all_rows:
        return {"status": "INCOMPLETE", "reason": "MISSING_OBSERVATIONS_OR_FORECASTS", "scores": []}
    scores=[]
    for snap in snaps:
        rows=snap.get("forecast_rows") or []
        if not rows: continue
        # Fixture and adapter rows share the WP-07 variable shape; score only paired rows.
        scores.append(dict(score_pairs(rows, observations, timeliness=snap.get("timeliness", "ON_TIME")), snapshot_id=snap.get("snapshot_id"), case_id=spec["case_id"]))
    report = None
    # When adapter rows carry WP-07 identities, preserve the authoritative pairing report.
    if spec.get("expected_hours") and all_rows and all(k in all_rows[0] for k in ("case_id", "model", "location_key", "valid_time")):
        report = run_backtest_report(case_id=spec["case_id"], window_start=spec["window_start"], window_end=spec["window_end"], expected_hours=spec.get("expected_hours", []), observations=observations, forecasts=all_rows, decisions=[], expected_models=spec.get("expected_models", []), expected_location_keys=spec.get("expected_location_keys", []), expected_pairings=spec.get("expected_pairings", {}))
    wp_failed = report is not None and report.get("status") not in ("PASS", "COMPLETE")
    result = {"status": "COMPLETE" if scores and all(x.get("status")=="COMPLETE" for x in scores) and not wp_failed else "INCOMPLETE", "scores": scores, "observations_used": len(observations), "forecast_rows_used": len(all_rows)}
    if report is not None: result["wp07_report"] = report
    return result
