import os
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from backfill import parse_cb0024_archive, run_backfill
from compare import compare_case
from cwa import CWAClient
from config import load_config
from scoring import score_pairs


class PR18ReviewFixTests(unittest.TestCase):
    def test_snapshot_decision_and_clear_outcome_are_propagated(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {"elevation_m": 100}, "expected_pairings": {}}
        snap = {"snapshot_id": "CASE:D-0", "decision": {"decision_class": "NO-GO"}, "forecast_rows": [{"valid_time": "2026-12-27T20:00:00+08:00", "variables": {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}}]}
        obs = [{"valid_time": "2026-12-27T20:00:00+08:00", "station_alt_m": 100, "variables": {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 12, "precipitation_mm": 0}}]
        score = compare_case(spec, [snap], obs)["scores"][0]
        self.assertEqual(score["decision_class"], "NO-GO")
        self.assertEqual(score["verified_outcome"], "UNFAVORABLE")

    def test_outcome_paths_filter_missing_codes_pair_scope_cloud_and_explicit_reason(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": {}}
        row = {"valid_time": "2026-12-27T20:00:00+08:00", "station_id": "S1", "variables": {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}}
        missing = dict(row, station_id="S1", variables=dict(row["variables"], wind_speed_ms=-99, precipitation_mm=-99))
        score = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], [missing])["scores"][0]
        self.assertIsNone(score["verified_outcome"])
        self.assertEqual(score["unverified_reason"], "cloud_cover_not_observed")
        no_pair_spec = dict(spec, expected_pairings={"m": {"case:CASE:elev_100m": ["OTHER"]}})
        no_pair = compare_case(no_pair_spec, [{"snapshot_id": "s", "forecast_rows": [dict(row, model="m", location_key="case:CASE:elev_100m")]}], [dict(missing, station_id="S1")])["scores"][0]
        self.assertEqual(no_pair["paired_rows"], 0)
        self.assertEqual(no_pair["unverified_reason"], "no_paired_observations")
        explicit = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], [missing], outcomes={"s": "not-a-verdict"})["scores"][0]
        self.assertEqual(explicit["unverified_reason"], "explicit_outcome_unrecognized")

    def test_cloud_present_but_wind_and_precipitation_missing_stays_unverified(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": {}}
        row = {"valid_time": "2026-12-27T20:00:00+08:00", "station_id": "S1", "variables": {"temperature_c": 10}}
        obs = {"valid_time": row["valid_time"], "station_id": "S1", "variables": {"temperature_c": 10, "cloud_cover_pct": 10, "wind_speed_ms": -99, "precipitation_mm": -99}}
        score = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], [obs])["scores"][0]
        self.assertIsNone(score["verified_outcome"])

    def test_cloud_missing_code_stays_unverified_with_cloud_reason(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": {}}
        row = {"valid_time": "2026-12-27T20:00:00+08:00", "station_id": "S1", "variables": {"temperature_c": 10}}
        obs = {"valid_time": row["valid_time"], "station_id": "S1", "variables": {"temperature_c": 10, "cloud_cover_pct": -99, "wind_speed_ms": 2, "precipitation_mm": 0}}
        score = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], [obs])["scores"][0]
        self.assertIsNone(score["verified_outcome"])
        self.assertEqual(score["unverified_reason"], "cloud_cover_not_observed")

    def test_outcome_ignores_unpaired_extreme_observation(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": {"m": {"case:CASE:elev_100m": ["S1"]}}}
        row = {"valid_time": "2026-12-27T20:00:00+08:00", "model": "m", "location_key": "case:CASE:elev_100m", "variables": {"temperature_c": 10}}
        obs = [
            {"valid_time": row["valid_time"], "station_id": "S1", "variables": {"temperature_c": 10, "precipitation_mm": 0, "wind_speed_ms": 2}},
            {"valid_time": row["valid_time"], "station_id": "FAR", "variables": {"temperature_c": 10, "precipitation_mm": 50, "wind_speed_ms": 15}},
        ]
        score = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], obs)["scores"][0]
        self.assertEqual(score["paired_rows"], 1)
        self.assertIsNone(score["verified_outcome"])
        self.assertEqual(score["unverified_reason"], "cloud_cover_not_observed")

    def test_unmapped_single_station_fails_closed_for_nonempty_and_empty_pairings(self):
        row = {"valid_time": "2026-12-27T20:00:00+08:00", "model": "m", "location_key": "case:CASE:elev_100m", "variables": {"temperature_c": 10}}
        obs = [{"valid_time": row["valid_time"], "station_id": "S1", "variables": {"temperature_c": 11}}]
        for pairings in ({"m": {"case:CASE:elev_100m": ["OTHER"]}}, {}):
            spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": pairings}
            result = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [row]}], obs)
            self.assertEqual(result["scores"][0]["paired_rows"], 0)
            self.assertEqual(result["status"], "INCOMPLETE")

    def test_expected_pairings_fail_closed_and_multi_station_pair(self):
        base = {"valid_time": "2026-12-27T20:00:00+08:00", "variables": {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}}
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {}, "expected_pairings": {"m": {"case:CASE:elev_100m": ["S1", "S2"]}}}
        rows = [dict(base, model="m", location_key="case:CASE:elev_100m")]
        obs = [dict(base, station_id="S1"), dict(base, station_id="S2")]
        result = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": rows}], obs)
        self.assertEqual(result["scores"][0]["paired_rows"], 2)
        unmapped = compare_case(spec, [{"snapshot_id": "s", "forecast_rows": [dict(base, model="m", location_key="case:CASE:far")]}], obs)
        self.assertEqual(unmapped["scores"][0]["paired_rows"], 0)

    def test_lapse_rate_override_and_missing_altitude_provenance(self):
        f = [{"valid_time": "2026-12-27T20:00:00+08:00", "variables": {"temperature_c": 10}}]
        o = [{"valid_time": "2026-12-27T20:00:00+08:00", "variables": {"temperature_c": 12}}]
        with patch.dict(os.environ, {"DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM": "7.5"}, clear=False):
            score = score_pairs(f, o, target_elevation_m=500, lapse_rate_c_per_km=7.5)
        self.assertEqual(score["temperature_adjustment"]["lapse_rate_c_per_km"], 7.5)
        self.assertEqual(score["temperature_adjustment"]["applied_rows"], 0)
        self.assertEqual(score["temperature_adjustment"]["skipped_missing_station_alt"], 1)
        with self.assertRaises(ValueError):
            load_config(env={"DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM": "0"})

    def test_compare_uses_environment_lapse_rate_when_spec_has_none(self):
        spec = {"case_id": "CASE", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00", "resolved": {"elevation_m": 100}, "expected_pairings": {}}
        snap = {"snapshot_id": "s", "forecast_rows": [{"valid_time": "2026-12-27T20:00:00+08:00", "variables": {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}}]}
        obs = [{"valid_time": "2026-12-27T20:00:00+08:00", "station_alt_m": 1100, "variables": {"temperature_c": 2.5, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}}]
        with patch.dict(os.environ, {"DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM": "7.5"}, clear=False):
            score = compare_case(spec, [snap], obs)["scores"][0]
        self.assertEqual(score["temperature_adjustment"]["lapse_rate_c_per_km"], 7.5)
        self.assertAlmostEqual(score["variables"]["temperature_c"]["mae"], 0.0)

    def test_required_api_key_never_falls_back_to_s3(self):
        calls = []
        def opener(req, timeout=0):
            calls.append(req.full_url.split("?")[0])
            raise HTTPError(req.full_url, 401, "unauthorized", {}, None)
        with self.assertRaises(RuntimeError):
            CWAClient(env={"CWA_API_KEY": "test-key-only"}, urlopen_fn=opener).fetch_dataset_json("C-B0024-002", require_api_key=True)
        self.assertEqual(len(calls), 1)
        self.assertIn("opendata.cwa.gov.tw", calls[0])

    def test_empty_manned_ids_do_not_fetch_manned_archive(self):
        class Fake:
            _urlopen_fn = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("offline"))
            def __init__(self): self.ids = []
            def fetch_dataset_json(self, dataset_id, **kwargs):
                self.ids.append(dataset_id)
                return {"cwaopendata": {}}, {"acquired_at": "now", "sha256": "x", "url": "u", "http_status": 200}
        fake = Fake()
        run_backfill(fake, case_id="CASE", window_start_iso="2026-12-27T20:00:00+08:00", window_end_iso="2026-12-27T21:00:00+08:00", manned_station_ids=[], auto_station_ids=["S1"], include_auto_archive=True)
        self.assertEqual(fake.ids, ["C-B0024-002"])


if __name__ == "__main__":
    unittest.main()
