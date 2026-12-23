"""WP-08: HOLD-DATA gate, multi-source disagreement handling, and calibration guard.

Hard rules:
- Emit HOLD-DATA whenever freshness, observation coverage, or required multi-model forecast
  coverage fails — never coerce missing data into GO or NO-GO.
- Detect material inter-source disagreement (e.g., GFS vs ECMWF cloud cover spread > threshold,
  or CWA township weather text conflicting with NWP cloud cover) and downgrade confidence / emit
  explicit disagreement flags.
- Block model weight calibration unless independent paired backtest cases >= MIN_CALIBRATION_SAMPLES
  (never promote one observation into a permanent rule).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from reliability import parse_iso_timestamp, utc_now_iso


DEFAULT_WEIGHTS = {
    "gfs_seamless": 0.5,
    "ecmwf_ifs025": 0.5,
}

MIN_CALIBRATION_CASES = 30
CLOUD_SPREAD_DISAGREEMENT_PCT = 30.0
CLOUD_GO_MAX_PCT = 30.0
CLOUD_NOGO_MIN_PCT = 65.0
MIN_COVERAGE_RATIO = 0.70

CLEAR_WEATHER_WORDS = ("晴",)
OVERCAST_WEATHER_WORDS = ("陰", "雨", "霧", "雷")


@dataclass(frozen=True)
class CalibrationRequest:
    independent_case_count: int
    proposed_weights: Dict[str, float]
    evidence_summary: str


def evaluate_calibration_guard(req: CalibrationRequest) -> Dict[str, Any]:
    """Enforce DDS rule: do not calibrate model weights without adequate independent evidence."""
    if req.independent_case_count < MIN_CALIBRATION_CASES:
        return {
            "allowed": False,
            "status": "BLOCKED_INSUFFICIENT_EVIDENCE",
            "independent_case_count": req.independent_case_count,
            "required_minimum_cases": MIN_CALIBRATION_CASES,
            "active_weights": dict(DEFAULT_WEIGHTS),
            "note": (
                f"Calibration blocked: {req.independent_case_count} < {MIN_CALIBRATION_CASES} "
                "independent validated cases. Preserving default equal weights."
            ),
        }
    total_w = sum(req.proposed_weights.values())
    if abs(total_w - 1.0) > 1e-6 or any(v < 0.0 for v in req.proposed_weights.values()):
        return {
            "allowed": False,
            "status": "BLOCKED_INVALID_WEIGHTS",
            "active_weights": dict(DEFAULT_WEIGHTS),
            "note": "Proposed weights must be non-negative and sum to 1.0.",
        }
    return {
        "allowed": True,
        "status": "ELIGIBLE_REQUIRES_OWNER_APPROVAL",
        "independent_case_count": req.independent_case_count,
        "required_minimum_cases": MIN_CALIBRATION_CASES,
        "proposed_weights": dict(req.proposed_weights),
        "active_weights": dict(DEFAULT_WEIGHTS),
        "note": "Minimum sample threshold met; weight change still requires explicit Product Owner approval.",
    }


def _avg(values: List[Optional[float]]) -> Optional[float]:
    valid = [float(v) for v in values if v is not None]
    if not valid:
        return None
    return round(sum(valid) / len(valid), 1)


def baseline_naive_decision(
    *,
    case_id: str,
    window_start: str,
    window_end: str,
    model_clouds: Dict[str, List[Optional[float]]],
) -> Dict[str, Any]:
    """Baseline (pre-WP-08) naive decision: averages any available model without HOLD-DATA or disagreement check."""
    all_vals = [v for vals in model_clouds.values() for v in vals if v is not None]
    mean_cloud = _avg(all_vals)
    if mean_cloud is None:
        verdict = "BORDERLINE"
    elif mean_cloud <= CLOUD_GO_MAX_PCT:
        verdict = "GO"
    elif mean_cloud >= CLOUD_NOGO_MIN_PCT:
        verdict = "NO-GO"
    else:
        verdict = "BORDERLINE"
    return {
        "policy_version": "baseline.naive.v0",
        "case_id": case_id,
        "decided_at": utc_now_iso(),
        "window_start": window_start,
        "window_end": window_end,
        "decision": verdict,
        "confidence": "UNVALIDATED",
        "disagreement_flag": False,
        "mean_cloud_pct": mean_cloud,
    }


def guarded_decision(
    *,
    case_id: str,
    window_start: str,
    window_end: str,
    expected_hours: int,
    model_clouds: Dict[str, List[Optional[float]]],
    model_freshness: Dict[str, bool],
    station_obs_fresh: bool,
    station_obs_count: int,
    cwa_weather_texts: Optional[List[str]] = None,
    cwa_township_available: Optional[bool] = None,
    weights: Optional[Dict[str, float]] = None,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """WP-08 guarded decision policy with HOLD-DATA and source disagreement handling."""
    active_weights = dict(weights or DEFAULT_WEIGHTS)
    decided_at = now_iso or utc_now_iso()
    hold_reasons: List[str] = []
    disagreement_reasons: List[str] = []

    # 0. Temporal guard: never issue GO/NO-GO for an already-elapsed window using post-event data
    dec_dt = parse_iso_timestamp(decided_at)
    end_dt = parse_iso_timestamp(window_end)
    if dec_dt is not None and end_dt is not None and dec_dt > end_dt:
        hold_reasons.append("target_window_already_elapsed_post_event")

    # 1. Data freshness & station observation gate
    if not station_obs_fresh or station_obs_count <= 0:
        hold_reasons.append("missing_or_stale_station_observations")

    valid_models: Dict[str, float] = {}
    for model_name, series in model_clouds.items():
        fresh = model_freshness.get(model_name, False)
        non_null = [v for v in series if v is not None]
        coverage = (len(non_null) / expected_hours) if expected_hours > 0 else 0.0
        if not fresh:
            hold_reasons.append(f"stale_forecast:{model_name}")
            continue
        if coverage < MIN_COVERAGE_RATIO:
            hold_reasons.append(f"insufficient_coverage:{model_name}:{len(non_null)}/{expected_hours}")
            continue
        valid_models[model_name] = round(sum(non_null) / len(non_null), 1)

    if len(valid_models) == 0:
        hold_reasons.append("no_valid_fresh_forecast_models")

    # 2. Check inter-model disagreement (GFS vs ECMWF spread)
    spread_pct: Optional[float] = None
    if len(valid_models) >= 2:
        vals = list(valid_models.values())
        spread_pct = round(max(vals) - min(vals), 1)
        if spread_pct >= CLOUD_SPREAD_DISAGREEMENT_PCT:
            disagreement_reasons.append(
                f"nwp_cloud_spread_high:{spread_pct}pct>={CLOUD_SPREAD_DISAGREEMENT_PCT}pct"
            )
    elif len(valid_models) == 1:
        # Single-model fallback cannot verify cross-model agreement
        hold_reasons.append("single_model_only_missing_independent_cross_check")

    # 3. Check CWA township weather vs NWP cloud cover disagreement
    weighted_cloud: Optional[float] = None
    if valid_models:
        w_sum = 0.0
        v_sum = 0.0
        for m, avg_c in valid_models.items():
            w = active_weights.get(m, 1.0 / len(valid_models))
            w_sum += w
            v_sum += w * avg_c
        weighted_cloud = round(v_sum / w_sum, 1) if w_sum > 0 else None

    if cwa_weather_texts and weighted_cloud is not None:
        has_clear = any(any(tok in txt for tok in CLEAR_WEATHER_WORDS) for txt in cwa_weather_texts)
        has_overcast = any(any(tok in txt for tok in OVERCAST_WEATHER_WORDS) for txt in cwa_weather_texts)
        if has_clear and not has_overcast and weighted_cloud >= CLOUD_NOGO_MIN_PCT:
            disagreement_reasons.append(
                f"cwa_clear_vs_nwp_overcast:nwp_cloud={weighted_cloud}pct"
            )
        elif has_overcast and weighted_cloud <= CLOUD_GO_MAX_PCT:
            disagreement_reasons.append(
                f"cwa_overcast_vs_nwp_clear:nwp_cloud={weighted_cloud}pct"
            )

    disagreement_flag = len(disagreement_reasons) > 0

    # 4. Final decision determination
    if hold_reasons:
        verdict = "HOLD-DATA"
        confidence = "LOW"
    elif disagreement_flag:
        # Never issue high-confidence GO when sources strongly disagree
        verdict = "HOLD-DATA" if (spread_pct is not None and spread_pct >= 45.0) else "BORDERLINE"
        confidence = "LOW"
    elif weighted_cloud is not None and weighted_cloud <= CLOUD_GO_MAX_PCT:
        verdict = "GO"
        confidence = "MEDIUM"
    elif weighted_cloud is not None and weighted_cloud >= CLOUD_NOGO_MIN_PCT:
        verdict = "NO-GO"
        confidence = "MEDIUM"
    else:
        verdict = "BORDERLINE"
        confidence = "LOW"

    missing_cwa_text_control = cwa_township_available is False
    if missing_cwa_text_control:
        confidence = "LOW"

    return {
        "policy_version": "dds.weather.guarded.v1",
        "case_id": case_id,
        "decided_at": decided_at,
        "window_start": window_start,
        "window_end": window_end,
        "decision": verdict,
        "confidence": confidence,
        "disagreement_flag": disagreement_flag,
        "evidence_refs": {
            "valid_models": valid_models,
            "station_obs_fresh": station_obs_fresh,
            "station_obs_count": station_obs_count,
            "cwa_weather_texts": cwa_weather_texts or [],
            "cwa_township_available": cwa_township_available,
        },
        "rationale": {
            "weighted_cloud_pct": weighted_cloud,
            "model_spread_pct": spread_pct,
            "hold_reasons": hold_reasons,
            "disagreement_reasons": disagreement_reasons,
            "warnings": (["missing_cwa_township_weather_text_risk_control"]
                         if missing_cwa_text_control else []),
            "weights_used": active_weights,
        },
    }


def run_policy_comparison_suite() -> Dict[str, Any]:
    """Run independent synthetic test cases comparing baseline vs WP-08 guarded policy."""
    scenarios = [
        {
            "case_id": "SYNTH-IND-01-MISSING-OBS",
            "description": "Forecasts look clear (15%), but station observations are missing/stale.",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [15.0] * 10, "ecmwf_ifs025": [18.0] * 10},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": False,
            "station_obs_count": 0,
            "cwa_weather_texts": ["晴"],
            "expected_guarded_decision": "HOLD-DATA",
        },
        {
            "case_id": "SYNTH-IND-02-MODEL-DISAGREEMENT",
            "description": "GFS predicts clear (10%) while ECMWF predicts overcast (75%), spread=65%.",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [10.0] * 10, "ecmwf_ifs025": [75.0] * 10},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": True,
            "station_obs_count": 5,
            "cwa_weather_texts": ["多雲"],
            "expected_guarded_decision": "HOLD-DATA",
        },
        {
            "case_id": "SYNTH-IND-03-CWA-NWP-CONFLICT",
            "description": "NWP says clear (20%) while CWA township forecast reports overcast/rain.",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [20.0] * 10, "ecmwf_ifs025": [22.0] * 10},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": True,
            "station_obs_count": 5,
            "cwa_weather_texts": ["陰短暫雨"],
            "expected_guarded_decision": "BORDERLINE",
        },
        {
            "case_id": "SYNTH-IND-04-AGREED-CLEAR",
            "description": "Fresh station obs + both GFS (12%) & ECMWF (18%) agree clear + CWA clear.",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [12.0] * 10, "ecmwf_ifs025": [18.0] * 10},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": True,
            "station_obs_count": 5,
            "cwa_weather_texts": ["晴"],
            "expected_guarded_decision": "GO",
        },
        {
            "case_id": "SYNTH-IND-05-AGREED-OVERCAST",
            "description": "Fresh station obs + both GFS (85%) & ECMWF (90%) agree overcast + CWA overcast.",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [85.0] * 10, "ecmwf_ifs025": [90.0] * 10},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": True,
            "station_obs_count": 5,
            "cwa_weather_texts": ["陰"],
            "expected_guarded_decision": "NO-GO",
        },
        {
            "case_id": "SYNTH-IND-06-PARTIAL-COVERAGE",
            "description": "Target window only has 4/10 hours due to forecast rollover (like BT-0001 live probe).",
            "expected_hours": 10,
            "model_clouds": {"gfs_seamless": [10.0] * 4, "ecmwf_ifs025": [12.0] * 4},
            "model_freshness": {"gfs_seamless": True, "ecmwf_ifs025": True},
            "station_obs_fresh": True,
            "station_obs_count": 5,
            "cwa_weather_texts": ["晴"],
            "expected_guarded_decision": "HOLD-DATA",
        },
    ]

    results = []
    for sc in scenarios:
        base = baseline_naive_decision(
            case_id=sc["case_id"],
            window_start="2026-12-20T20:00:00+08:00",
            window_end="2026-12-21T05:00:00+08:00",
            model_clouds=sc["model_clouds"],
        )
        guard = guarded_decision(
            case_id=sc["case_id"],
            window_start="2026-12-20T20:00:00+08:00",
            window_end="2026-12-21T05:00:00+08:00",
            expected_hours=sc["expected_hours"],
            model_clouds=sc["model_clouds"],
            model_freshness=sc["model_freshness"],
            station_obs_fresh=sc["station_obs_fresh"],
            station_obs_count=sc["station_obs_count"],
            cwa_weather_texts=sc["cwa_weather_texts"],
            now_iso="2026-12-20T04:00:00+00:00",
        )
        results.append(
            {
                "case_id": sc["case_id"],
                "description": sc["description"],
                "baseline_decision": base["decision"],
                "guarded_decision": guard["decision"],
                "guarded_confidence": guard["confidence"],
                "disagreement_flag": guard["disagreement_flag"],
                "hold_reasons": guard["rationale"]["hold_reasons"],
                "disagreement_reasons": guard["rationale"]["disagreement_reasons"],
                "matches_expected": guard["decision"] == sc["expected_guarded_decision"],
            }
        )

    calib_blocked = evaluate_calibration_guard(
        CalibrationRequest(
            independent_case_count=1,
            proposed_weights={"gfs_seamless": 0.3, "ecmwf_ifs025": 0.7},
            evidence_summary="Single retrospective case BT-0001",
        )
    )

    return {
        "schema": "dds.weather.policy_comparison.v1",
        "generated_at": utc_now_iso(),
        "note": "Offline independent synthetic test cases verifying HOLD-DATA, disagreement detection, and calibration guard. Not a claim of live accuracy.",
        "all_cases_passed": all(r["matches_expected"] for r in results),
        "cases": results,
        "calibration_guard_check": calib_blocked,
    }
