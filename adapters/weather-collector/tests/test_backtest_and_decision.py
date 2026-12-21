"""Tests for WP-07 backtest pairing/metrics and WP-08 HOLD-DATA/disagreement/calibration guard."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backfill import generate_expected_hourly_slots
from backtest import (
    DEFAULT_POINT_PAIRING_ALLOWED_ROLES,
    DEFAULT_POINT_PAIRING_MAX_DISTANCE_KM,
    DEFAULT_POINT_PAIRING_MAX_ELEVATION_DIFF_M,
    FallbackStationReference,
    PointPairingPolicy,
    run_backtest_report,
    sanitize_location_key,
)
from config import load_config
from reliability import compute_content_hash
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
        self.assertEqual(report["decision_evaluation"]["hits"], "N/A")
        self.assertEqual(report["decision_evaluation"]["hit_rate_pct"], "N/A")
        self.assertFalse(report["decision_evaluation"]["decision_records"][0]["content_hash_valid"])
        self.assertEqual(report["decision_evaluation"]["decision_records"][0]["record_type"], "retrospective")

    def test_cwa_township_pairing_preserves_canonical_identity_and_excludes_unrelated_townships(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T21:00:00+08:00")
        observations = [
            {
                "case_id": "BT-TOWN",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": "大湖鄉", "geocode": "10005080",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 16.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "C0E610",
                "station_name": "馬都安",
                "town": "泰安鄉", "geocode": "10005180",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 11.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "467571",
                "station_name": "新竹",
                "town": "竹北市", "geocode": "10004010",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 20.0},
            },
            {
                "case_id": "BT-TOWN",
                "station_id": "467280",
                "station_name": "後龍",
                "town": None, "geocode": "10005030",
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

    def test_adversarial_cwa_township_per_row_matching_excludes_mismatched_and_missing_town_hours(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T22:00:00+08:00")
        observations = [
            # Hour 20:00: mismatched town (must NOT be paired even though latest hour 22:00 matches 大湖鄉)
            {
                "case_id": "BT-ADV-TOWN",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": "泰安鄉", "geocode": "10005180",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 5.0},
            },
            # Hour 21:00: missing town on row (must NOT inherit 大湖鄉 from latest hour or station_metadata)
            {
                "case_id": "BT-ADV-TOWN",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": None, "geocode": "10005080",
                "obs_time": "2026-12-14T21:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 99.0},
            },
            # Hour 22:00: valid matching town 大湖鄉 (ONLY this hour should pair)
            {
                "case_id": "BT-ADV-TOWN",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": "大湖鄉", "geocode": "10005080",
                "obs_time": "2026-12-14T22:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 16.0},
            },
            # Station whose row town is None even though station_metadata says 大湖鄉 -> must fail closed
            {
                "case_id": "BT-ADV-TOWN",
                "station_id": "C0META",
                "station_name": "僅有中繼資料測站",
                "town": None, "geocode": "10005080",
                "obs_time": "2026-12-14T22:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 16.0},
            },
        ]
        forecasts = [
            {
                "case_id": "BT-ADV-TOWN",
                "source": "cwa_s3_opendata",
                "model": "cwa_F-D0047-013",
                "location_key": "township:10005080:大湖鄉",
                "valid_time": slot,
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 17.0},
                "provenance": {"geocode": "10005080", "town_name": "大湖鄉"},
            }
            for slot in slots
        ]
        report = run_backtest_report(
            case_id="BT-ADV-TOWN",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T22:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
            station_metadata={
                "K2E710": {"town": "大湖鄉", "geocode": "10005080"},
                "C0META": {"town": "大湖鄉", "geocode": "10005080"},
            },
        )
        m = report["models"]["cwa_F-D0047-013"]
        self.assertEqual(list(m["by_station"].keys()), ["K2E710"])
        self.assertNotIn("C0META", m["by_station"])
        self.assertIn("missing_row_town", m["excluded_stations"]["C0META"])

        st = m["by_station"]["K2E710"]
        # Only 22:00+08:00 (14:00Z) matched -> paired_hours=1, observed_hours=1, MAE=1.0 (not distorted by 5.0 or 99.0)
        self.assertEqual(st["observed_hours"], 1)
        self.assertEqual(st["paired_hours"], 1)
        self.assertEqual(st["variables"]["temperature_c"]["n_paired"], 1)
        self.assertEqual(st["variables"]["temperature_c"]["mae"], 1.0)
        self.assertEqual(st["variables"]["temperature_c"]["bias"], 1.0)
        self.assertEqual(
            st["excluded_row_hours"],
            {
                "2026-12-14T12:00:00+00:00": "conflicting_row_geocode",
                "2026-12-14T13:00:00+00:00": "missing_row_town",
            },
        )
        # Excluded mismatched/missing-town rows must not inflate status to PASS
        self.assertEqual(report["status"], "PARTIAL")

        # Reverse order without station_metadata: latest hour mismatches while earlier hour matches
        rev_report = run_backtest_report(
            case_id="BT-ADV-TOWN",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T22:00:00+08:00",
            expected_hours=slots,
            observations=[
                {
                    "case_id": "BT-ADV-TOWN",
                    "station_id": "K2E710",
                    "town": "大湖鄉", "geocode": "10005080",
                    "obs_time": "2026-12-14T20:00:00+08:00",
                    "data_status": "OBSERVED",
                    "variables": {"temperature_c": 16.0},
                },
                {
                    "case_id": "BT-ADV-TOWN",
                    "station_id": "K2E710",
                    "town": "泰安鄉", "geocode": "10005080",
                    "obs_time": "2026-12-14T22:00:00+08:00",
                    "data_status": "OBSERVED",
                    "variables": {"temperature_c": 5.0},
                },
            ],
            forecasts=forecasts,
            decisions=[],
        )
        rev_st = rev_report["models"]["cwa_F-D0047-013"]["by_station"]["K2E710"]
        self.assertEqual(rev_st["paired_hours"], 1)
        self.assertEqual(rev_st["variables"]["temperature_c"]["mae"], 1.0)
        self.assertEqual(
            rev_st["excluded_row_hours"],
            {"2026-12-14T14:00:00+00:00": "row_township_mismatch:泰安鄉!=大湖鄉"},
        )

    def test_adversarial_sensitive_location_keys_are_redacted_across_all_diagnostics(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T20:00:00+08:00")
        raw_coord_unmapped = "24.381234,120.901234"
        raw_coord_case_suffix = "case:BT-PRIV:lat24.381234_lon120.901234"
        raw_coord_case_mismatch = "case:24.381234,120.901234:elev_750m"
        raw_secret_mapped = "poi:苗栗大湖秘密巷99號_CWA-SECRET-99999999"

        observations = [
            {
                "case_id": "BT-PRIV",
                "station_id": "C0E610",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            },
            {
                "case_id": "BT-PRIV",
                "station_id": "K2E710",
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 18.0},
            },
        ]
        forecasts = [
            # Unmapped raw coordinate key
            {
                "case_id": "BT-PRIV",
                "model": "gfs_seamless",
                "location_key": raw_coord_unmapped,
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
            # Case-mismatched key embedding coordinates in case slot
            {
                "case_id": "BT-PRIV",
                "model": "gfs_seamless",
                "location_key": raw_coord_case_mismatch,
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            },
            # Point forecast embedding coordinates in suffix (unmapped -> fails closed and appears in excluded_stations)
            {
                "case_id": "BT-PRIV",
                "model": "ecmwf_ifs025",
                "location_key": raw_coord_case_suffix,
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.5},
            },
            # Explicitly mapped arbitrary key containing private address & secret token
            {
                "case_id": "BT-PRIV",
                "model": "custom_nwp",
                "location_key": raw_secret_mapped,
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 15.0},
            },
        ]
        report = run_backtest_report(
            case_id="BT-PRIV",
            window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00",
            expected_hours=slots,
            observations=observations,
            forecasts=forecasts,
            decisions=[],
            location_station_map={raw_secret_mapped: ["C0E610"]},
        )
        serialized = json.dumps(report, ensure_ascii=False)
        for sensitive in (
            "24.381234",
            "120.901234",
            "秘密巷99號",
            "CWA-SECRET-99999999",
            raw_coord_unmapped,
            raw_coord_case_suffix,
            raw_secret_mapped,
        ):
            self.assertNotIn(sensitive, serialized)

        # Safe deterministic redacted identities are retained across diagnostics and pairing outputs
        safe_unmapped = sanitize_location_key(raw_coord_unmapped)
        safe_suffix = sanitize_location_key(raw_coord_case_suffix)
        safe_secret = sanitize_location_key(raw_secret_mapped)
        self.assertTrue(safe_unmapped.startswith("redacted_location:"))
        self.assertTrue(safe_suffix.startswith("case:BT-PRIV:redacted_"))
        self.assertTrue(safe_secret.startswith("redacted_location:"))
        self.assertIn(f"unmapped_or_unsupported_location_key:{safe_unmapped}", report["excluded_forecasts"])
        self.assertIn(safe_suffix, report["models"]["ecmwf_ifs025"]["by_location"])
        self.assertIn(safe_secret, report["pairing_policy"]["location_station_map"])
        self.assertEqual(
            report["models"]["custom_nwp"]["by_station"]["C0E610"]["forecast_location_key"],
            safe_secret,
        )
        # Non-sensitive canonical keys remain readable verbatim
        self.assertEqual(sanitize_location_key("township:10005080:大湖鄉"), "township:10005080:大湖鄉")
        self.assertEqual(sanitize_location_key("case:DDS-ASTRO-BT-0001:elev_750m"), "case:DDS-ASTRO-BT-0001:elev_750m")
        self.assertEqual(sanitize_location_key("station:C0E610"), "station:C0E610")

    def test_fallback_reference_stations_are_labeled_isolated_and_never_silently_promoted(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T20:00:00+08:00")
        target = {
            "case_id": "DDS-ASTRO-BT-0001",
            "latitude": 24.381,
            "longitude": 120.901,
            "elevation_m": 750.0,
        }
        # Only valley station K2E710 (-464m) is available; precision elevation threshold (300m) excludes it
        observations = [
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "station_id": "K2E710",
                "station_name": "苗改生物防治研究中心",
                "town": "大湖鄉",
                "station_lat": 24.42286,
                "station_lon": 120.87183,
                "station_alt_m": 286.0,
                "obs_time": "2026-12-14T20:00:00+08:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 18.0},
            }
        ]
        station_meta = {"K2E710": {"selection_role": "nearest_geographic_station"}}
        forecasts = [
            {
                "case_id": "DDS-ASTRO-BT-0001",
                "source": "open_meteo",
                "model": "ecmwf_ifs025",
                "location_key": "case:DDS-ASTRO-BT-0001:elev_750m",
                "valid_time": "2026-12-14T20:00:00+08:00",
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            }
        ]
        policy = PointPairingPolicy(
            max_distance_km=15.0,
            max_abs_elevation_diff_m=300.0,
            allowed_station_roles=("primary_elevation_match", "nearest_geographic_station", "flanking_reference"),
        )

        # Without explicit fallback_references -> never silently enabled
        no_fb = run_backtest_report(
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
        self.assertFalse(no_fb["fallback_reference_summary"]["enabled"])
        self.assertEqual(no_fb["models"]["ecmwf_ifs025"]["fallback_reference_by_station"], {})
        self.assertEqual(no_fb["models"]["ecmwf_ifs025"]["by_station"], {})

        # With explicit opt-in fallback reference -> labeled separately, excluded from precision metrics & PASS & WP-08
        with_fb = run_backtest_report(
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
            fallback_references=[
                FallbackStationReference(
                    location_key="case:DDS-ASTRO-BT-0001:elev_750m",
                    station_id="K2E710",
                    reference_type="nearest_station_reference",
                    reason="primary_elevation_station_missing_archive",
                )
            ],
        )
        self.assertEqual(with_fb["status"], "PARTIAL")  # Must NOT promote to PASS
        self.assertEqual(with_fb["total_paired_variable_samples"], 0)  # Precision samples remain 0
        self.assertEqual(with_fb["models"]["ecmwf_ifs025"]["by_station"], {})
        self.assertIn("K2E710", with_fb["models"]["ecmwf_ifs025"]["excluded_stations"])

        fb_entry = with_fb["models"]["ecmwf_ifs025"]["fallback_reference_by_station"]["K2E710"]
        self.assertEqual(fb_entry["reference_type"], "nearest_station_reference")
        self.assertTrue(fb_entry["is_fallback_reference"])
        self.assertFalse(fb_entry["included_in_precision_metrics"])
        self.assertFalse(fb_entry["eligible_for_wp08_calibration"])
        self.assertEqual(fb_entry["paired_hours"], 1)
        self.assertEqual(fb_entry["variables"]["temperature_c"]["mae"], 4.0)

        fb_summary = with_fb["fallback_reference_summary"]
        self.assertTrue(fb_summary["enabled"])
        self.assertEqual(fb_summary["fallback_station_count"], 1)
        self.assertEqual(fb_summary["fallback_paired_variable_samples"], 1)
        self.assertEqual(fb_summary["reference_types_used"], ["nearest_station_reference"])
        self.assertFalse(fb_summary["included_in_precision_metrics"])
        self.assertFalse(fb_summary["eligible_for_wp08_calibration"])

        # Unsupported fallback reference_type is rejected fail-closed
        with self.assertRaises(ValueError):
            FallbackStationReference(
                location_key="case:DDS-ASTRO-BT-0001:elev_750m",
                station_id="K2E710",
                reference_type="unlabeled_proxy",
            )

    def test_pass_gate_withholds_pass_on_partial_coverage_and_allows_full_coverage(self) -> None:
        slots = generate_expected_hourly_slots("2026-12-14T20:00:00+08:00", "2026-12-14T23:00:00+08:00")
        self.assertEqual(len(slots), 4)

        # Case A: Full observations (4/4) but partial forecast coverage (2/4) -> must NOT PASS
        obs_full = [
            {
                "case_id": "BT-GATE",
                "station_id": "C0E610",
                "obs_time": slot,
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            }
            for slot in slots
        ]
        fcst_partial = [
            {
                "case_id": "BT-GATE",
                "model": "ecmwf_ifs025",
                "location_key": "station:C0E610",
                "valid_time": slot,
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.5},
            }
            for slot in slots[:2]
        ]
        rep_partial_fcst = run_backtest_report(
            case_id="BT-GATE",
            window_start=slots[0],
            window_end=slots[-1],
            expected_hours=slots,
            observations=obs_full,
            forecasts=fcst_partial,
            decisions=[],
        )
        self.assertEqual(rep_partial_fcst["status"], "PARTIAL")
        self.assertFalse(rep_partial_fcst["pass_gate"]["passed"])
        self.assertEqual(rep_partial_fcst["pass_gate"]["full_coverage_station_pair_count"], 0)
        self.assertIn(
            "insufficient_forecast_coverage:ecmwf_ifs025:station:C0E610:2/4",
            rep_partial_fcst["pass_gate"]["failure_reasons"],
        )
        self.assertIn(
            "insufficient_paired_hours:ecmwf_ifs025:station:C0E610:C0E610:2/4",
            rep_partial_fcst["pass_gate"]["failure_reasons"],
        )
        self.assertTrue(
            any("PASS withheld" in msg for msg in rep_partial_fcst["missing_evidence_reasons"])
        )

        # Case B: Two stations with 2/4 observed hours each (aggregate 4 >= 4) -> must NOT PASS
        obs_split = [
            {
                "case_id": "BT-GATE",
                "station_id": "C0E610",
                "obs_time": slot,
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0},
            }
            for slot in slots[:2]
        ] + [
            {
                "case_id": "BT-GATE",
                "station_id": "C2F990",
                "obs_time": slot,
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 13.0},
            }
            for slot in slots[2:]
        ]
        fcst_point_full = [
            {
                "case_id": "BT-GATE",
                "model": "gfs_seamless",
                "location_key": "case:BT-GATE:elev_750m",
                "valid_time": slot,
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.0},
            }
            for slot in slots
        ]
        rep_split_obs = run_backtest_report(
            case_id="BT-GATE",
            window_start=slots[0],
            window_end=slots[-1],
            expected_hours=slots,
            observations=obs_split,
            forecasts=fcst_point_full,
            decisions=[],
            location_station_map={"case:BT-GATE:elev_750m": ["C0E610", "C2F990"]},
        )
        self.assertEqual(rep_split_obs["status"], "PARTIAL")
        self.assertFalse(rep_split_obs["pass_gate"]["passed"])
        self.assertIn(
            "insufficient_paired_hours:gfs_seamless:case:BT-GATE:elev_750m:C0E610:2/4",
            rep_split_obs["pass_gate"]["failure_reasons"],
        )
        self.assertIn(
            "insufficient_paired_hours:gfs_seamless:case:BT-GATE:elev_750m:C2F990:2/4",
            rep_split_obs["pass_gate"]["failure_reasons"],
        )

        # Case C: 4/4 paired timestamps, but 1 hour lacks any pairable numeric variable -> must NOT PASS
        obs_missing_var = [
            {
                "case_id": "BT-GATE",
                "station_id": "C0E610",
                "obs_time": slot,
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 14.0, "relative_humidity_pct": 80.0} if idx < 3 else {},
            }
            for idx, slot in enumerate(slots)
        ]
        fcst_full = [
            {
                "case_id": "BT-GATE",
                "model": "ecmwf_ifs025",
                "location_key": "station:C0E610",
                "valid_time": slot,
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 14.5, "relative_humidity_pct": 81.0},
            }
            for slot in slots
        ]
        rep_missing_var = run_backtest_report(
            case_id="BT-GATE",
            window_start=slots[0],
            window_end=slots[-1],
            expected_hours=slots,
            observations=obs_missing_var,
            forecasts=fcst_full,
            decisions=[],
        )
        self.assertEqual(rep_missing_var["status"], "PARTIAL")
        self.assertFalse(rep_missing_var["pass_gate"]["passed"])
        self.assertIn(
            "insufficient_paired_variable_hours:ecmwf_ifs025:station:C0E610:C0E610:3/4",
            rep_missing_var["pass_gate"]["failure_reasons"],
        )

        # Case D: Full 4/4 pre-event forecast + 4/4 observed + 4/4 paired variable hours -> PASS
        rep_full = run_backtest_report(
            case_id="BT-GATE",
            window_start=slots[0],
            window_end=slots[-1],
            expected_hours=slots,
            observations=obs_full,
            forecasts=fcst_full,
            decisions=[],
            required_variables=("temperature_c",),
            expected_models=["ecmwf_ifs025"], expected_location_keys=["station:C0E610"],
            expected_pairings={"ecmwf_ifs025": {"station:C0E610": ["C0E610"]}},
        )
        self.assertEqual(rep_full["status"], "PASS")
        self.assertTrue(rep_full["pass_gate"]["passed"])
        self.assertEqual(rep_full["pass_gate"]["failure_reasons"], [])
        self.assertEqual(rep_full["pass_gate"]["full_coverage_station_pair_count"], 1)

    def test_required_variables_and_finite_values_are_fail_closed(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "REQ", "station_id": "C0E610", "obs_time": slot,
                "data_status": "OBSERVED", "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "REQ", "model": "m", "location_key": "station:C0E610",
                 "valid_time": slot, "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": 11.0, "relative_humidity_pct": float("nan")}}]
        rep = run_backtest_report(case_id="REQ", window_start=slot, window_end=slot,
                                  expected_hours=[slot], observations=obs, forecasts=fcst, decisions=[])
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertEqual(rep["models"]["m"]["by_station"]["C0E610"]["paired_hours_with_variables"], 0)
        self.assertEqual(rep["models"]["m"]["by_station"]["C0E610"]["variables"]["relative_humidity_pct"]["n_paired"], 0)

    def test_infinite_values_enter_pairing_and_are_excluded(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "SAFE", "station_id": "S1", "town": "大湖鄉", "geocode": "10005080", "obs_time": slot,
                "data_status": "OBSERVED", "variables": {"temperature_c": float("inf"), "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "SAFE", "model": "cwa_m", "location_key": "township:10005080:大湖鄉",
                 "valid_time": slot, "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": float("-inf"), "relative_humidity_pct": 80.0},
                 "provenance": {"geocode": "10005080", "town_name": "大湖鄉"}}]
        rep = run_backtest_report(case_id="SAFE", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=obs, forecasts=fcst, decisions=[])
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertEqual(rep["models"]["cwa_m"]["by_location"]["township:10005080:大湖鄉"]["by_station"]["S1"]["variables"]["temperature_c"]["n_paired"], 0)

    def test_missing_authoritative_geocode_is_excluded_with_reason(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "NO-GEO", "station_id": "S1", "town": "大湖鄉", "obs_time": slot,
                "data_status": "OBSERVED", "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "NO-GEO", "model": "cwa_m", "location_key": "township:10005080:大湖鄉",
                 "valid_time": slot, "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0},
                 "provenance": {"geocode": "10005080", "town_name": "大湖鄉"}}]
        rep = run_backtest_report(case_id="NO-GEO", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=obs, forecasts=fcst, decisions=[])
        self.assertIn("missing_authoritative_geocode", rep["models"]["cwa_m"]["excluded_stations"]["S1"])

    def test_default_dual_variable_requirement_can_pass(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "DUAL", "station_id": "S1", "obs_time": slot, "data_status": "OBSERVED",
                "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "DUAL", "model": "m", "location_key": "station:S1", "valid_time": slot,
                 "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}]
        rep = run_backtest_report(case_id="DUAL", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=obs, forecasts=fcst, decisions=[], expected_models=["m"],
                                  expected_location_keys=["station:S1"], expected_pairings={"m": {"station:S1": ["S1"]}})
        self.assertTrue(rep["pass_gate"]["passed"])
        self.assertEqual(rep["required_variables"], ["temperature_c", "relative_humidity_pct"])

    def test_expected_station_absence_and_pre_decision_snapshot(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "EXP", "station_id": "C0E610", "obs_time": slot,
                "data_status": "OBSERVED", "variables": {"temperature_c": 10.0}}]
        forecasts = [
            {"case_id": "EXP", "model": "m", "location_key": "station:C0E610", "valid_time": slot,
             "acquired_at": "2026-12-14T03:00:00+00:00", "variables": {"temperature_c": 11.0}},
            {"case_id": "EXP", "model": "m", "location_key": "station:C0E610", "valid_time": slot,
             "acquired_at": "2026-12-14T05:00:00+00:00", "variables": {"temperature_c": 99.0}},
        ]
        rep = run_backtest_report(case_id="EXP", window_start=slot, window_end=slot,
                                  expected_hours=[slot], observations=obs, forecasts=forecasts,
                                  decisions=[{"id": 1, "case_id": "EXP", "decided_at": "2026-12-14T04:00:00+00:00", "decision": "GO"}],
                                  expected_station_ids=[], expected_models=["m"], expected_location_keys=["station:C0E610"],
                                  expected_pairings={"m": {"station:C0E610": ["C0E610", "MISSING"]}})
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("expected_station_not_matched:m:station:C0E610:MISSING", rep["pass_gate"]["failure_reasons"])
        evidence = rep["decision_snapshot_evidence"][0]
        self.assertEqual(evidence["selected_acquired_at"], ["2026-12-14T03:00:00+00:00"])
        self.assertEqual(evidence["rejected_after_decision_count"], 1)
        self.assertEqual(
            rep["decision_snapshot_scoring"]["by_decision"]["1"]["models"]["m"]["by_station"]["C0E610"]["variables"]["temperature_c"]["mae"],
            1.0,
        )

    def test_expected_model_and_location_batch_absence_withholds_pass(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        row = {"case_id": "SETS", "station_id": "S1", "obs_time": slot, "data_status": "OBSERVED",
               "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}
        fcst = {"case_id": "SETS", "model": "m", "location_key": "station:S1", "valid_time": slot,
                "acquired_at": "2026-12-14T04:00:00+00:00",
                "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}
        rep = run_backtest_report(case_id="SETS", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=[row], forecasts=[fcst], decisions=[],
                                  expected_models=["m", "missing-model"], expected_location_keys=["station:S1", "station:missing"])
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_model:missing-model", rep["pass_gate"]["failure_reasons"])
        self.assertIn("missing_expected_location:station:missing", rep["pass_gate"]["failure_reasons"])

    def test_omitted_expected_sets_fail_closed_even_with_complete_rows(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "OMIT", "station_id": "S1", "obs_time": slot, "data_status": "OBSERVED",
                "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "OMIT", "model": "m", "location_key": "station:S1", "valid_time": slot,
                 "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}]
        rep = run_backtest_report(case_id="OMIT", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=obs, forecasts=fcst, decisions=[])
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_model_set", rep["pass_gate"]["failure_reasons"])
        self.assertIn("missing_expected_location_set", rep["pass_gate"]["failure_reasons"])

    def test_multiple_decisions_have_independent_snapshot_cutoffs(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "MULTI", "station_id": "S1", "obs_time": slot, "data_status": "OBSERVED",
                "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        forecasts = [{"case_id": "MULTI", "model": "m", "location_key": "station:S1", "valid_time": slot,
                      "acquired_at": at, "variables": {"temperature_c": temp, "relative_humidity_pct": 80.0}}
                     for at, temp in (("2026-12-14T03:00:00+00:00", 11.0), ("2026-12-14T05:00:00+00:00", 12.0))]
        decisions = [{"id": 1, "case_id": "MULTI", "decided_at": "2026-12-14T04:00:00+00:00", "decision": "GO"},
                     {"id": 2, "case_id": "MULTI", "decided_at": "2026-12-14T06:00:00+00:00", "decision": "GO"},
                     {"id": 3, "case_id": "OTHER", "decided_at": "2026-12-14T06:00:00+00:00", "decision": "GO"}]
        rep = run_backtest_report(case_id="MULTI", window_start=slot, window_end=slot, expected_hours=[slot],
                                  observations=obs, forecasts=forecasts, decisions=decisions)
        self.assertEqual(sorted(rep["decision_snapshot_scoring"]["by_decision"]), ["1", "2"])
        self.assertEqual(rep["decision_snapshot_scoring"]["by_decision"]["1"]["cutoff_decided_at"], decisions[0]["decided_at"])
        self.assertEqual(rep["decision_snapshot_scoring"]["by_decision"]["2"]["cutoff_decided_at"], decisions[1]["decided_at"])
        self.assertEqual(rep["decision_snapshot_scoring"]["by_decision"]["1"]["models"]["m"]["by_station"]["S1"]["variables"]["temperature_c"]["mae"], 1.0)
        self.assertEqual(rep["decision_snapshot_scoring"]["by_decision"]["2"]["models"]["m"]["by_station"]["S1"]["variables"]["temperature_c"]["mae"], 2.0)

    def test_invalid_decision_timestamp_is_explicitly_blocked(self) -> None:
        rep = run_backtest_report(case_id="BAD-TIME", window_start="2026-12-14T20:00:00+08:00",
                                  window_end="2026-12-14T20:00:00+08:00", expected_hours=[], observations=[],
                                  forecasts=[], decisions=[{"id": 7, "case_id": "BAD-TIME", "decided_at": "not-a-time"}])
        self.assertEqual(rep["decision_snapshot_scoring"]["status"], "PARTIAL")
        self.assertEqual(rep["decision_snapshot_scoring"]["by_decision"]["7"]["status"], "INVALID_DECISION_RECORD")

    def test_original_immutable_decision_is_evaluated_with_valid_hash(self) -> None:
        decision = {
            "id": 8,
            "case_id": "IMMUTABLE",
            "policy_version": "wp08-v1",
            "decided_at": "2026-12-14T19:00:00+08:00",
            "window_start": "2026-12-14T20:00:00+08:00",
            "window_end": "2026-12-14T21:00:00+08:00",
            "decision": "GO",
            "confidence": 0.8,
            "disagreement_flag": False,
            "evidence_refs": {"forecast": "f-1"},
        }
        decision["content_hash"] = compute_content_hash({
            "case_id": decision["case_id"], "policy_version": decision["policy_version"],
            "decided_at": decision["decided_at"], "window_start": decision["window_start"],
            "window_end": decision["window_end"], "decision": decision["decision"],
            "confidence": decision["confidence"], "disagreement_flag": False,
            "evidence_refs": decision["evidence_refs"],
        })
        report = run_backtest_report(
            case_id="IMMUTABLE", window_start=decision["window_start"], window_end=decision["window_end"],
            expected_hours=[], observations=[], forecasts=[], decisions=[decision],
            verified_outcomes={"IMMUTABLE": "FAVORABLE"},
        )
        evaluation = report["decision_evaluation"]
        self.assertEqual(evaluation["hits"], 1)
        record = evaluation["decision_records"][0]
        self.assertEqual(record["record_type"], "original_immutable")
        self.assertFalse(record["retrospective"])
        self.assertTrue(record["content_hash_valid"])

    def test_decision_snapshot_evidence_excludes_forecast_outside_expected_window(self) -> None:
        report = run_backtest_report(
            case_id="WINDOW", window_start="2026-12-14T20:00:00+08:00", window_end="2026-12-14T20:00:00+08:00",
            expected_hours=["2026-12-14T20:00:00+08:00"], observations=[],
            forecasts=[{"case_id": "WINDOW", "model": "m", "location_key": "station:S1",
                        "valid_time": "2026-12-14T21:00:00+08:00", "acquired_at": "2026-12-14T03:00:00+00:00"}],
            decisions=[{"id": 1, "case_id": "WINDOW", "decided_at": "2026-12-14T04:00:00+00:00"}],
        )
        self.assertEqual(report["decision_snapshot_evidence"][0]["selected_snapshot_count"], 0)

    def test_missing_duplicate_ids_and_other_case_scoring_are_explicit(self) -> None:
        invalid = run_backtest_report(
            case_id="IDS", window_start="2026-12-14T20:00:00+08:00", window_end="2026-12-14T20:00:00+08:00",
            expected_hours=[], observations=[], forecasts=[],
            decisions=[{"case_id": "IDS", "decided_at": "2026-12-14T04:00:00+00:00"},
                       {"id": 2, "case_id": "IDS", "decided_at": "2026-12-14T04:00:00+00:00"},
                       {"id": 2, "case_id": "IDS", "decided_at": "2026-12-14T05:00:00+00:00"}],
        )
        scoring = invalid["decision_snapshot_scoring"]
        self.assertEqual(scoring["status"], "PARTIAL")
        self.assertEqual(scoring["by_decision"]["None"]["status"], "INVALID_DECISION_RECORD")
        self.assertTrue(scoring["by_decision"]["2#duplicate-2"]["invalid_decision_id"])
        other = run_backtest_report(
            case_id="IDS", window_start="2026-12-14T20:00:00+08:00", window_end="2026-12-14T20:00:00+08:00",
            expected_hours=[], observations=[], forecasts=[],
            decisions=[{"id": 9, "case_id": "OTHER", "decided_at": "2026-12-14T04:00:00+00:00"}],
        )
        self.assertEqual(other["decision_snapshot_scoring"]["status"], "N/A")
        self.assertEqual(other["decision_evaluation"]["decision_records"], [])

    def test_disjoint_model_location_station_pairings_can_pass(self) -> None:
        slots = ["2026-12-14T20:00:00+08:00"]
        observations = [{"case_id": "DISJOINT", "station_id": sid, "obs_time": slots[0],
                         "data_status": "OBSERVED", "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}
                        for sid in ("S1", "S2")]
        forecasts = [{"case_id": "DISJOINT", "model": "m", "location_key": f"station:{sid}",
                      "valid_time": slots[0], "acquired_at": "2026-12-14T04:00:00+00:00",
                      "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}
                     for sid in ("S1", "S2")]
        rep = run_backtest_report(case_id="DISJOINT", window_start=slots[0], window_end=slots[0], expected_hours=slots,
                                  observations=observations, forecasts=forecasts, decisions=[],
                                  expected_models=["m"], expected_location_keys=["station:S1", "station:S2"],
                                  expected_pairings={"m": {"station:S1": ["S1"], "station:S2": ["S2"]}})
        self.assertTrue(rep["pass_gate"]["passed"])

    def test_expected_pairing_and_station_scope_cannot_be_omitted(self) -> None:
        rep = run_backtest_report(
            case_id="SCOPE", window_start="2026-12-14T20:00:00+08:00", window_end="2026-12-14T20:00:00+08:00",
            expected_hours=[], observations=[], forecasts=[], decisions=[], expected_models=["m"],
            expected_location_keys=["station:S1"],
        )
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_pairing_scope:all", rep["pass_gate"]["failure_reasons"])
        self.assertIn("missing_expected_station_set", rep["pass_gate"]["failure_reasons"])

    def test_expected_pairing_must_cover_each_declared_location(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "LOC-SCOPE", "station_id": "S1", "obs_time": slot, "data_status": "OBSERVED",
                "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}]
        fcst = [{"case_id": "LOC-SCOPE", "model": "m", "location_key": "station:S1", "valid_time": slot,
                 "acquired_at": "2026-12-14T04:00:00+00:00",
                 "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}]
        rep = run_backtest_report(
            case_id="LOC-SCOPE", window_start=slot, window_end=slot, expected_hours=[slot], observations=obs,
            forecasts=fcst, decisions=[], expected_models=["m"],
            expected_location_keys=["station:S1", "station:S2"],
            expected_pairings={"m": {"station:S1": ["S1"]}},
        )
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_pairing:m:station:S2", rep["pass_gate"]["failure_reasons"])

    def test_expected_pairing_scope_is_model_specific(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        observations = [{"case_id": "MODEL-SCOPE", "station_id": sid, "obs_time": slot, "data_status": "OBSERVED",
                         "variables": {"temperature_c": 10.0, "relative_humidity_pct": 80.0}}
                        for sid in ("S1", "S2")]
        forecasts = [{"case_id": "MODEL-SCOPE", "model": "m2", "location_key": f"station:{sid}",
                      "valid_time": slot, "acquired_at": "2026-12-14T04:00:00+00:00",
                      "variables": {"temperature_c": 11.0, "relative_humidity_pct": 81.0}}
                     for sid in ("S1", "S2")]
        rep = run_backtest_report(
            case_id="MODEL-SCOPE", window_start=slot, window_end=slot, expected_hours=[slot],
            observations=observations, forecasts=forecasts, decisions=[], expected_models=["m1", "m2"],
            expected_location_keys=["station:S1", "station:S2"],
            expected_pairings={"m1": {"station:S1": ["S1"], "station:S2": ["S2"]},
                               "m2": {"station:S1": ["S1"], "station:S2": ["S2"]}},
        )
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_pairing:m1:station:S2", rep["pass_gate"]["failure_reasons"])

    def test_empty_expected_pairing_station_list_fails_closed(self) -> None:
        rep = run_backtest_report(
            case_id="EMPTY-STATION-SCOPE", window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00", expected_hours=[], observations=[], forecasts=[], decisions=[],
            expected_models=["m"], expected_location_keys=["station:S1"],
            expected_pairings={"m": {"station:S1": []}},
        )
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("missing_expected_pairing_scope:m:station:S1", rep["pass_gate"]["failure_reasons"])

    def test_undeclared_expected_pairing_model_fails_closed(self) -> None:
        rep = run_backtest_report(
            case_id="EXTRA-SCOPE", window_start="2026-12-14T20:00:00+08:00",
            window_end="2026-12-14T20:00:00+08:00", expected_hours=[], observations=[], forecasts=[], decisions=[],
            expected_models=["m"], expected_location_keys=["station:S1"],
            expected_pairings={"m": {"station:S1": ["S1"]}, "extra": {"station:S1": ["S1"]}},
        )
        self.assertFalse(rep["pass_gate"]["passed"])
        self.assertIn("unexpected_expected_pairing_model:extra", rep["pass_gate"]["failure_reasons"])

    def test_conflicting_township_geocode_is_excluded(self) -> None:
        slot = "2026-12-14T20:00:00+08:00"
        obs = [{"case_id": "GEO", "station_id": "C0E610", "town": "大湖鄉", "geocode": "999",
                "obs_time": slot, "data_status": "OBSERVED", "variables": {"temperature_c": 10.0}}]
        fcst = [{"case_id": "GEO", "source": "cwa_township_forecast", "model": "cwa_m",
                 "location_key": "township:10005080:大湖鄉", "valid_time": slot,
                 "acquired_at": "2026-12-14T04:00:00+00:00", "variables": {"temperature_c": 11.0},
                 "provenance": {"geocode": "10005080", "town_name": "大湖鄉"}}]
        rep = run_backtest_report(case_id="GEO", window_start=slot, window_end=slot,
                                  expected_hours=[slot], observations=obs, forecasts=fcst, decisions=[])
        self.assertEqual(rep["models"]["cwa_m"]["by_location"]["township:10005080:大湖鄉"]["by_station"], {})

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
