"""Tests for WP-07 backtest pairing/metrics and WP-08 HOLD-DATA/disagreement/calibration guard."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backfill import generate_expected_hourly_slots
from backtest import (
    DEFAULT_POINT_PAIRING_ALLOWED_ROLES,
    DEFAULT_POINT_PAIRING_MAX_DISTANCE_KM,
    DEFAULT_POINT_PAIRING_MAX_ELEVATION_DIFF_M,
    PointPairingPolicy,
    run_backtest_report,
)
from config import load_config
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
                "case_id": "TEST-CASE",
                "station_id": "C0E610",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0, "relative_humidity_pct": 80.0, "wind_speed_ms": 2.0},
            },
            {
                "case_id": "TEST-CASE",
                "station_id": "C0E610",
                "obs_time": "2026-12-14T21:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 13.0, "relative_humidity_pct": 84.0, "wind_speed_ms": 1.0},
            },
            {
                "case_id": "TEST-CASE",
                "station_id": "C0E610",
                "obs_time": "2026-12-14T22:00:00+08:00",
                "data_status": "MISSING_SENSOR",
                "variables": {},
            },
            # Unrelated distant station in same case/window must be excluded from station:C0E610 pairing
            {
                "case_id": "TEST-CASE",
                "station_id": "467571",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 22.0, "relative_humidity_pct": 60.0, "wind_speed_ms": 5.0},
            },
        ]
        forecasts = [
            # Pre-event forecasts (acquired 12:00+08:00 before 20:00/21:00 valid_time)
            {
                "case_id": "TEST-CASE",
                "model": "ecmwf_ifs025",
                "location_key": "station:C0E610",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 15.0, "relative_humidity_pct": 76.0, "wind_speed_ms": 3.0},
            },
            {
                "case_id": "TEST-CASE",
                "model": "ecmwf_ifs025",
                "location_key": "station:C0E610",
                "valid_time": "2026-12-14T21:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 12.0, "relative_humidity_pct": 80.0, "wind_speed_ms": 1.0},
            },
            # Post-event forecast (acquired AFTER valid_time -> must be rejected!)
            {
                "case_id": "TEST-CASE",
                "model": "gfs_seamless",
                "location_key": "station:C0E610",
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
        ec_model = report["models"]["ecmwf_ifs025"]
        self.assertEqual(list(ec_model["by_station"].keys()), ["C0E610"])
        self.assertNotIn("467571", ec_model["by_station"])
        self.assertIn("467571", ec_model["excluded_stations"])
        ec = ec_model["by_station"]["C0E610"]
        self.assertEqual(ec["forecast_location_key"], "station:C0E610")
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

    def test_cwa_township_pairing_preserves_canonical_identity_and_excludes_unrelated_townships(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T21:00:00+08:00")
        observations = [
            {
                "case_id": "BT-TOWN",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": "大湖鄉",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 16.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "C0E610",
                "station_name": "馬都安",
                "town": "泰安鄉",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 11.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "467571",
                "station_name": "新竹",
                "town": "竹北市",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 20.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "467280",
                "station_name": "後龍",
                "town": None,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 19.0},
            },
        ]
        forecasts = [
            # Explicit canonical location_key for 大湖鄉
            {
                "case_id": "BT-TOWN",
                "source": "cwa_s3_opendata",
                "model": "cwa_F-D0047-013",
                "location_key": "township:10005080:大湖鄉",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 17.0},
                "provenance": {"geocode": "10005080", "town_name": "大湖鄉"},
            },
            # Derived canonical identity from provenance for 泰安鄉 (same model, same hour)
            {
                "case_id": "BT-TOWN",
                "source": "cwa_township_forecast",
                "model": "cwa_F-D0047-013",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 10.0},
                "provenance": {"geocode": "10005180", "town_name": "泰安鄉"},
            },
        ]
        report = run_backtest_report(
            case_id="BT-TOWN",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T21:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
        )
        m = report["models"]["cwa_F-D0047-013"]
        self.assertIn("township:10005080:大湖鄉", m["by_location"])
        self.assertIn("township:10005180:泰安鄉", m["by_location"])
        # Each township forecast pairs ONLY with its own matching township station
        self.assertEqual(
            list(m["by_location"]["township:10005080:大湖鄉"]["by_station"].keys()),
            ["K2E710"],
        )
        self.assertEqual(
            list(m["by_location"]["township:10005180:泰安鄉"]["by_station"].keys()),
            ["C0E610"],
        )
        self.assertEqual(sorted(m["by_station"].keys()), ["C0E610", "K2E710"])
        self.assertEqual(m["by_station"]["K2E710"]["forecast_location_key"], "township:10005080:大湖鄉")
        self.assertEqual(m["by_station"]["K2E710"]["variables"]["temperature_c"]["bias"], 1.0)
        self.assertEqual(m["by_station"]["C0E610"]["forecast_location_key"], "township:10005180:泰安鄉")
        self.assertEqual(m["by_station"]["C0E610"]["variables"]["temperature_c"]["bias"], -1.0)
        # Unrelated township (竹北市) and missing-town station (後龍) are strictly excluded
        self.assertNotIn("467571", m["by_station"])
        self.assertNotIn("467280", m["by_station"])
        self.assertIn("467571", m["excluded_stations"])
        self.assertIn("467280", m["excluded_stations"])

    def test_point_forecast_pairing_with_explicit_location_station_map(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T20:00:00+08:00")
        observations = [
            {
                "case_id": "BT-MAP",
                "station_id": "C0E610",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            },
            {
                "case_id": "BT-MAP",
                "station_id": "K2E710",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 18.0},
            },
            {
                "case_id": "BT-MAP",
                "station_id": "467571",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 21.0},
            },
        ]
        forecasts = [
            {
                "case_id": "BT-MAP",
                "source": "open_meteo",
                "model": "ecmwf_ifs025",
                "location_key": "case:BT-MAP:elev_750m",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.5},
            }
        ]
        report = run_backtest_report(
            case_id="BT-MAP",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
            location_station_map={"case:BT-MAP:elev_750m": ["C0E610"]},
        )
        m = report["models"]["ecmwf_ifs025"]
        self.assertEqual(list(m["by_station"].keys()), ["C0E610"])
        self.assertEqual(m["by_station"]["C0E610"]["variables"]["temperature_c"]["mae"], 0.5)
        self.assertNotIn("K2E710", m["by_station"])
        self.assertNotIn("467571", m["by_station"])
        self.assertIn("K2E710", m["excluded_stations"])
        self.assertIn("467571", m["excluded_stations"])

    def test_point_forecast_pairing_with_configurable_distance_elevation_and_role_policy(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T20:00:00+08:00")
        target = {
            "case_id": "DDS-ASTRO-BT-0001",
            "latitude": 24.381234,
            "longitude": 120.901234,
            "elevation_m": 750.0,
        }
        observations = [
            # Eligible: primary_elevation_match (~8.35 km, +100 m)
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "C0E610",
                "station_name": "馬都安",
                "station_lat": 24.45127,
                "station_lon": 120.93019,
                "station_alt_m": 850.0,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            },
            # Eligible under flanking_reference (~7.45 km, +268 m)
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "C2F990",
                "station_name": "摩天嶺",
                "station_lat": 24.32246,
                "station_lon": 120.93682,
                "station_alt_m": 1018.0,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 13.0},
            },
            # Excluded by elevation threshold: nearest_geographic_station (~5.51 km, -464 m)
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "station_lat": 24.42286,
                "station_lon": 120.87183,
                "station_alt_m": 286.0,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 18.0},
            },
            # Excluded by role & distance/elevation: synoptic_archive_reference (~51 km, -723 m)
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "467571",
                "station_name": "新竹",
                "station_lat": 24.82858,
                "station_lon": 121.01455,
                "station_alt_m": 26.9,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 19.5},
            },
            # Excluded because selection_role is missing (fail closed)
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "UNLABELED",
                "station_name": "未標註測站",
                "station_lat": 24.382,
                "station_lon": 120.902,
                "station_alt_m": 755.0,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.2},
            },
        ]
        station_meta = {
            "C0E610": {"selection_role": "primary_elevation_match"},
            "C2F990": {"selection_role": "flanking_reference"},
            "K2E710": {"selection_role": "nearest_geographic_station"},
            "467571": {"selection_role": "synoptic_archive_reference"},
        }
        forecasts = [
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "source": "open_meteo",
                "model": "gfs_seamless",
                "location_key": "case:DDS-ASTRO-BT-0001:elev_750m",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.5},
            }
        ]
        policy = PointPairingPolicy(
            max_distance_km=DEFAULT_POINT_PAIRING_MAX_DISTANCE_KM,
            max_abs_elevation_diff_m=DEFAULT_POINT_PAIRING_MAX_ELEVATION_DIFF_M,
            allowed_station_roles=DEFAULT_POINT_PAIRING_ALLOWED_ROLES,
        )
        report = run_backtest_report(
            case_id="DDS-ASTRO-BT-0001",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
            station_metadata=station_meta,
            target_location=target,
            point_pairing_policy=policy,
        )
        m = report["models"]["gfs_seamless"]
        self.assertEqual(sorted(m["by_station"].keys()), ["C0E610", "C2F990"])
        self.assertIn("elevation_diff_exceeds_threshold", m["excluded_stations"]["K2E710"])
        self.assertIn("disallowed_station_role", m["excluded_stations"]["467571"])
        self.assertIn("missing_station_role", m["excluded_stations"]["UNLABELED"])
        # Ensure exact private target coordinates are never serialized in report
        self.assertNotIn("24.381234", str(report))
        self.assertNotIn("120.901234", str(report))

        # Tightening allowed_station_roles to primary_elevation_match excludes flanking C2F990
        strict_policy = PointPairingPolicy(
            max_distance_km=15.0,
            max_abs_elevation_diff_m=300.0,
            allowed_station_roles=("primary_elevation_match",),
        )
        strict_report = run_backtest_report(
            case_id="DDS-ASTRO-BT-0001",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
            station_metadata=station_meta,
            target_location=target,
            point_pairing_policy=strict_policy,
        )
        self.assertEqual(list(strict_report["models"]["gfs_seamless"]["by_station"].keys()), ["C0E610"])
        self.assertIn("disallowed_station_role", strict_report["models"]["gfs_seamless"]["excluded_stations"]["C2F990"])

    def test_unmapped_missing_and_mismatched_identifiers_fail_closed(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T20:00:00+08:00")
        observations = [
            {
                "case_id": "BT-FAIL-CLOSED",
                "station_id": "C0E610",
                "town": "泰安鄉",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            },
            # Missing case_id -> rejected
            {
                "station_id": "K2E710",
                "town": "大湖鄉",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 16.0},
            },
            # Mismatched case_id -> rejected
            {
                "case_id": "OTHER-CASE",
                "station_id": "C2F990",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 13.0},
            },
        ]
        forecasts = [
            # Point forecast with NO explicit mapping and NO explicit PointPairingPolicy -> fail closed
            {
                "case_id": "BT-FAIL-CLOSED",
                "model": "ecmwf_ifs025",
                "location_key": "case:BT-FAIL-CLOSED:elev_750m",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
            # Missing location_key -> fail closed
            {
                "case_id": "BT-FAIL-CLOSED",
                "model": "gfs_seamless",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
            # Malformed township key -> fail closed
            {
                "case_id": "BT-FAIL-CLOSED",
                "model": "cwa_F-D0047-013",
                "location_key": "township::大湖鄉",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
            # Forecast case_id embedded in location_key mismatches target case_id -> fail closed
            {
                "case_id": "BT-FAIL-CLOSED",
                "model": "ecmwf_ifs025",
                "location_key": "case:WRONG-CASE:elev_750m",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
        ]
        report = run_backtest_report(
            case_id="BT-FAIL-CLOSED",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
        )
        self.assertEqual(report["total_paired_variable_samples"], 0)
        self.assertNotEqual(report["status"], "PASS")
        self.assertEqual(report["observed_station_count"], 1)
        self.assertEqual(report["excluded_observations"].get("missing_case_id"), 1)
        self.assertEqual(report["excluded_observations"].get("mismatched_case_id"), 1)
        self.assertEqual(report["excluded_forecasts"].get("missing_location_key"), 1)
        self.assertEqual(report["excluded_forecasts"].get("incomplete_township_location_key"), 1)
        self.assertIn("forecast_location_case_mismatch:WRONG-CASE!=BT-FAIL-CLOSED", report["excluded_forecasts"])
        self.assertEqual(report["models"]["ecmwf_ifs025"]["by_station"], {})
        self.assertIn(
            "unmapped_point_forecast_no_explicit_policy",
            report["models"]["ecmwf_ifs025"]["excluded_stations"]["C0E610"],
        )

    def test_pairing_policy_config_env_overrides_and_validation(self) -> None:
        cfg = load_config(
            env={
                "DDS_PAIRING_MAX_DISTANCE_KM": "12.5",
                "DDS_PAIRING_MAX_ELEVATION_DIFF_M": "250",
                "DDS_PAIRING_ALLOWED_ROLES": "primary_elevation_match",
                "DDS_PAIRING_LOCATION_STATION_MAP": '{"case:DDS-ASTRO-BT-0001:elev_750m": ["C0E610"]}',
            }
        )
        self.assertEqual(cfg.pairing_max_distance_km, 12.5)
        self.assertEqual(cfg.pairing_max_elevation_diff_m, 250.0)
        self.assertEqual(cfg.pairing_allowed_station_roles, ("primary_elevation_match",))
        self.assertEqual(
            cfg.pairing_location_station_map,
            {"case:DDS-ASTRO-BT-0001:elev_750m": ("C0E610",)},
        )
        with self.assertRaises(ValueError):
            PointPairingPolicy(max_distance_km=-1.0, max_abs_elevation_diff_m=300.0, allowed_station_roles=("primary_elevation_match",))
        with self.assertRaises(ValueError):
            PointPairingPolicy(max_distance_km=15.0, max_abs_elevation_diff_m=300.0, allowed_station_roles=())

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
