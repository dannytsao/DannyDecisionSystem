"""WP-07: Reproducible backtest pairing and evaluation engine.

Hard rules:
- Pair ONLY validated `data_status == 'OBSERVED'` station observations with forecasts by matching
  (valid_time, station/location, variable).
- Never substitute forecasts or reanalysis for missing observations.
- Return "N/A" whenever paired sample count is 0; always disclose sample sizes, denominators,
  coverage percentages, and spatial/elevation mismatch between station and forecast point.
- Preserve original decision records append-only; evaluation never mutates historical decisions.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from reliability import parse_iso_timestamp, utc_now_iso


PAIRABLE_NUMERIC_VARS = (
    "temperature_c",
    "relative_humidity_pct",
    "wind_speed_ms",
    "precipitation_mm",
)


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
) -> Dict[str, Any]:
    """Build a reproducible backtest report with strict pairing and honest PARTIAL/N/A handling."""
    expected_utc = [_canonical_hour_utc(h) for h in expected_hours]
    expected_set = {h for h in expected_utc if h is not None}
    n_expected_hours = len(expected_set)

    # Index validated OBSERVED records by (station_id, canonical_hour)
    obs_by_station: Dict[str, Dict[str, Dict[str, Any]]] = {}
    missing_obs_statuses: Dict[str, int] = {}
    for row in observations:
        st_status = row.get("data_status", "UNKNOWN")
        hr = _canonical_hour_utc(row.get("obs_time", ""))
        if hr not in expected_set:
            continue
        if st_status != "OBSERVED":
            missing_obs_statuses[st_status] = missing_obs_statuses.get(st_status, 0) + 1
            continue
        sid = row["station_id"]
        obs_by_station.setdefault(sid, {})[hr] = row

    # Index forecasts by (model, canonical_hour)
    fcst_by_model_hour: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for row in forecasts:
        hr = _canonical_hour_utc(row.get("valid_time", ""))
        if hr not in expected_set:
            continue
        model = row["model"]
        fcst_by_model_hour.setdefault(model, {}).setdefault(hr, []).append(row)

    # Count pre-event vs post-event forecast coverage
    model_summaries: Dict[str, Any] = {}
    total_paired_samples = 0

    for model, hour_map in sorted(fcst_by_model_hour.items()):
        selected_fcst: Dict[str, Dict[str, Any]] = {}
        rejected_post_event = 0
        for hr, cands in hour_map.items():
            picked = _pick_latest_pre_valid_forecast(cands, require_pre_event=require_pre_event_forecast)
            if picked is not None:
                selected_fcst[hr] = picked
            else:
                rejected_post_event += 1

        station_results: Dict[str, Any] = {}
        for sid, obs_hours in sorted(obs_by_station.items()):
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
            st_meta = (station_metadata or {}).get(sid, {})
            station_results[sid] = {
                "station_name": st_meta.get("station_name"),
                "distance_km": st_meta.get("distance_km"),
                "elevation_diff_m": st_meta.get("elevation_diff_m"),
                "observed_hours": len(obs_hours),
                "paired_hours": paired_hours,
                "expected_hours": n_expected_hours,
                "hour_coverage_pct": round(100.0 * paired_hours / n_expected_hours, 1) if n_expected_hours else "N/A",
                "variables": var_metrics,
            }

        model_summaries[model] = {
            "pre_event_forecast_hours": len(selected_fcst),
            "expected_hours": n_expected_hours,
            "forecast_coverage_pct": round(100.0 * len(selected_fcst) / n_expected_hours, 1) if n_expected_hours else "N/A",
            "rejected_post_event_hours": rejected_post_event,
            "by_station": station_results,
        }

    decision_eval = evaluate_decision_outcomes(decisions, verified_outcomes)

    observed_station_hours = sum(len(h) for h in obs_by_station.values())
    if total_paired_samples > 0 and observed_station_hours >= n_expected_hours:
        report_status = "PASS"
    elif observed_station_hours > 0 or len(fcst_by_model_hour) > 0:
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
        "models": model_summaries,
        "decision_evaluation": decision_eval,
        "accuracy_claim_policy": "No regional agreement or unvalidated accuracy claims are emitted; missing evidence returns explicit N/A.",
    }
