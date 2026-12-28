import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from capture import capture_station_observations
from cases import create_case
from cases_cli import main as cli_main
from geo import GazetteerResolver
from snapshots import FileSnapshotStore


class _Client:
    def __init__(self):
        self.calls = 0
    def fetch_station_observations(self, **kwargs):
        self.calls += 1
        return {"issue_time": "2026-12-27T20:00:00+08:00", "observations": [
            {"station_id": "S1", "obs_time": "2026-12-27T20:00:00+08:00", "data_status": "OBSERVED", "variables": {"temperature_c": 10}},
            {"station_id": "OTHER", "obs_time": "2026-12-27T20:00:00+08:00", "data_status": "OBSERVED", "variables": {"temperature_c": 99}},
        ]}


class CaptureArchiveTests(unittest.TestCase):
    def setUp(self):
        place = {"places": [{"name": "拉拉山巴陵鐵塔", "latitude": 24.684583, "longitude": 121.395250, "elevation_m": 1314, "county": "桃園市", "town": "復興區", "township_geocode": "68000130", "source": "fixture"}]}
        self.spec = create_case("拉拉山巴陵鐵塔", "2026-12-27", gazetteer=GazetteerResolver(place), cwa_locations=[{"LocationName": "復興區", "Geocode": "68000130"}], station_observations=[{"station_id": "S1", "station_lat": 24.684, "station_lon": 121.395, "station_alt_m": 1310, "data_status": "OBSERVED", "variables": {"temperature_c": 10}}])

    def test_in_window_append_and_station_time_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "observations.jsonl"; client = _Client(); now = datetime.fromisoformat("2026-12-27T21:00:00+08:00")
            first = capture_station_observations(self.spec, now, client, path)
            second = capture_station_observations(self.spec, now, client, path)
            self.assertEqual(first["captured"], 1); self.assertEqual(second["captured"], 0)
            self.assertEqual(len(path.read_text().splitlines()), 1)

    def test_outside_window_noop_does_not_call_source(self):
        with tempfile.TemporaryDirectory() as td:
            client = _Client(); out = capture_station_observations(self.spec, datetime.fromisoformat("2026-12-28T06:00:00+08:00"), client, Path(td) / "obs.jsonl")
            self.assertEqual(out["status"], "NOOP_AFTER_WINDOW"); self.assertEqual(client.calls, 0)

    def test_case_has_consistent_township_pairing_hours_and_week_dataset(self):
        self.assertEqual(self.spec["resolved"]["township_geocode"], "68000130")
        self.assertIn("township:68000130:復興區", self.spec["expected_location_keys"])
        self.assertIn("cwa_F-D0047-005", self.spec["expected_models"])
        self.assertIn("cwa_F-D0047-007", self.spec["expected_models"])
        self.assertEqual(len(self.spec["expected_hours"]), 10)
        self.assertEqual(self.spec["expected_pairings"]["cwa_F-D0047-005"]["township:68000130:復興區"], ["S1"])
        self.assertEqual(self.spec["expected_pairings"]["cwa_F-D0047-007"]["township:68000130:復興區"], ["S1"])
        with tempfile.TemporaryDirectory() as td:
            store = FileSnapshotStore(td); store.put_spec(self.spec)
            self.assertTrue(store.verify_case(self.spec["case_id"]))

    def test_cli_capture_without_key_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {}, clear=True):
                store=FileSnapshotStore(td); store.put_spec(self.spec)
                self.assertEqual(cli_main(["capture", self.spec["case_id"], "--data-dir", td, "--now", "2026-12-27T21:00:00+08:00"]), 2)


if __name__ == "__main__": unittest.main()
