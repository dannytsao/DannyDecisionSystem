import json
import tempfile
import unittest
from datetime import datetime, timezone

from app import forecast_days_for_window
from cases import create_case
from cwa import township_dataset_ids
from geo import GazetteerResolver
from compare import compare_case


class Stage2WiringTests(unittest.TestCase):
    def test_open_meteo_horizon_is_window_derived(self):
        now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        self.assertEqual(forecast_days_for_window("2026-12-27T20:00:00+08:00", now=now), 7)
        self.assertNotEqual(forecast_days_for_window("2026-12-21T20:00:00+08:00", now=now), 7)

    def test_taoyuan_dataset_mapping_and_mutation_probe(self):
        self.assertEqual(township_dataset_ids("桃園市"), {"short": "F-D0047-007", "week": "F-D0047-009"})
        from cwa import CWA_TOWNSHIP_DATASETS
        old = CWA_TOWNSHIP_DATASETS["桃園市"]
        CWA_TOWNSHIP_DATASETS["桃園市"] = {"short": "BROKEN", "week": "BROKEN"}
        try:
            self.assertEqual(township_dataset_ids("桃園市")["short"], "BROKEN")
            self.assertNotEqual(township_dataset_ids("桃園市")["short"], "F-D0047-007")
        finally:
            CWA_TOWNSHIP_DATASETS["桃園市"] = old

    def test_case_spec_wires_taoyuan_datasets_and_township(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        self.assertEqual(spec["cwa_datasets"], {"short": "F-D0047-007", "week": "F-D0047-009"})
        self.assertIn("township:10004070:復興區", spec["expected_location_keys"])

    def test_compare_backfill_missing_observation_is_incomplete(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        snap = {"snapshot_id": "C:D-7", "forecast_rows": [{"valid_time": "2026-12-27T20:00:00+08:00",
            "variables": {"temperature_c": 10}}]}
        import compare as compare_module
        original = compare_module.run_backfill
        compare_module.run_backfill = lambda *args, **kwargs: {
            "manned_archive": {"records": []}, "auto_archive": None,
            "substituted_with_forecast": False,
        }
        try:
            result = compare_case(spec, [snap], None, backfill_client=object())
        finally:
            compare_module.run_backfill = original
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["reason"], "MISSING_OBSERVATIONS_OR_FORECASTS")


if __name__ == "__main__":
    unittest.main()
