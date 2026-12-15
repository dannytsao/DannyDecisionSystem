"""Tests for WP-07 backtest pairing/metrics and WP-08 HOLD-DATA/disagreement/calibration guard."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backfill import generate_expected_hourly_slots
from backtest import run_backtest_report
from decision import (
    CalibrationRequest,
    evaluate_calibration_guard,
    guarded_decision,
    run_policy_comparison_suite,
)


class BacktestAndDecisionTests(unittest.TestCase):
    def test_backtest_exact_mae_bias_and_post_event_rejection(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T22:00:00+08:00")
        observations = [
            {
                "station_id": "C0E610",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0, "relative_humidity_pct": 80.0, "wind_speed_ms": 2.0},
            },
            {
                "station_id": "C0E610",
                "obs_time": "2026-12-14T21:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 13.0, "relative_humidity_pct": 84.0, "wind_speed_ms": 1.0},
            },
            {
                "station_id": "C0E610",
                "obs_time": "2026-12-14T22:00:00+08:00",
                "data_status": "MISSING_SENSOR",
                "variables": {},
            },
        ]
        forecasts = [
            # Pre-event forecasts (acquired 12:00+08:00 before 20:00/21:00 valid_time)
            {
                "model": "ecmwf_ifs025",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 15.0, "relative_humidity_pct": 76.0, "wind_speed_ms": 3.0},
            },
            {
                "model": "ecmwf_ifs025",
                "valid_time": "2026-12-14T21:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 12.0, "relative_humidity_pct": 80.0, "wind_speed_ms": 1.0},
            },
            # Post-event forecast (acquired AFTER valid_time -> must be rejected!)
            {
                "model": "gfs_seamless",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-15T02:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
        ]
        decisions = [
            {
                "id": 1,
                "case_id": "TEST-CASE",
                "decided_at": "2026-12-14T04:05:00+00:00",
                "policy_version": "dds.weather.guarded.v1",
                "decision": "GO",
            }
        ]
        report = run_backtest_report(
            case_id="TEST-CASE",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T22:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=decisions,
            verified_outcomes={"TEST-CASE": "FAVORABLE"},
        )
        ec = report["models"]["ecmwf_ifs025"]["by_station"]["C0E610"]
        self.assertEqual(ec["paired_hours"], 2)
        # Temp diffs: (15-14)=+1, (12-13)=-1 -> MAE=1.0, bias=0.0
        self.assertEqual(ec["variables"]["temperature_c"]["mae"], 1.0)
        self.assertEqual(ec["variables"]["temperature_c"]["bias"], 0.0)
        # Post-event GFS rejected
        self.assertEqual(report["models"]["gfs_seamless"]["pre_event_forecast_hours"], 0)
        self.assertEqual(report["models"]["gfs_seamless"]["rejected_post_event_hours"], 1)
        # Decision evaluation
        self.assertEqual(report["decision_evaluation"]["hits"], 1)
        self.assertEqual(report["decision_evaluation"]["hit_rate_pct"], 100.0)

    def test_backtest_returns_na_on_missing_evidence(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-15T05:00:00+08:00")
        report = run_backtest_report(
            case_id="DDS-ASTRO-BT-0001",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-15T05:00:00+08:00",
            expected_hours=slots,
            observations=[],
            forecasts=[],
            decisions=[],
        )
        self.assertEqual(report["status"], "N/A")
        self.assertEqual(report["total_paired_variable_samples"], 0)
        self.assertEqual(report["decision_evaluation"]["hit_rate_pct"], "N/A")

    def test_wp08_policy_suite_and_calibration_guard(self) -> None:
        suite = run_policy_comparison_suite()
        self.assertTrue(suite["all_cases_passed"])
        self.assertFalse(suite["calibration_guard_check"]["allowed"])
        self.assertEqual(suite["calibration_guard_check"]["status"], "BLOCKED_INSUFFICIENT_EVIDENCE")

        # Even at 30 independent cases, invalid weight sum is blocked
        bad_w = evaluate_calibration_guard(
            CalibrationRequest(
                independent_case_count=35,
                proposed_weights={"gfs_seamless": 0.8, "ecmwf_ifs025": 0.5},
                evidence_summary="bad sum",
            )
        )
        self.assertFalse(bad_w["allowed"])

        # Valid 35 cases -> eligible but still requires owner approval
        good_w = evaluate_calibration_guard(
            CalibrationRequest(
                independent_case_count=35,
                proposed_weights={"gfs_seamless": 0.4, "ecmwf_ifs025": 0.6},
                evidence_summary="35 independent nights",
            )
        )
        self.assertTrue(good_w["allowed"])
        self.assertEqual(good_w["status"], "ELIGIBLE_REQUIRES_OWNER_APPROVAL")

        # Single model without cross-check triggers HOLD-DATA
        single = guarded_decision(
            case_id="SINGLE-MODEL",
            window_start="2026-12-20T20:00:00+08:00",
            window_end="2026-12-21T05:00:00+08:00",
            expected_hours=10,
            model_clouds={"gfs_seamless": [10.0] * 10},
            model_freshness={"gfs_seamless": True},
            station_obs_fresh=True,
            station_obs_count=3,
            now_iso="2026-12-20T04:00:00+00:00",
        )
        self.assertEqual(single["decision"], "HOLD-DATA")

        # Post-event elapsed window must emit HOLD-DATA, never GO
        post_event = guarded_decision(
            case_id="ELAPSED-WINDOW",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-15T05:00:00+08:00",
            expected_hours=10,
            model_clouds={"gfs_seamless": [10.0] * 10, "ecmwf_ifs025": [12.0] * 10},
            model_freshness={"gfs_seamless": True, "ecmwf_ifs025": True},
            station_obs_fresh=True,
            station_obs_count=5,
            now_iso="2026-12-15T02:30:00+00:00",
        )
        self.assertEqual(post_event["decision"], "HOLD-DATA")
        self.assertIn("target_window_already_elapsed_post_event", post_event["rationale"]["hold_reasons"])


if __name__ == "__main__":
    unittest.main()
