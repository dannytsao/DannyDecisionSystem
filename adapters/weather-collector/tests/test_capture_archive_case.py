import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from capture import capture_station_observations
from cases import create_case
from cases_cli import main as cli_main
from geo import GazetteerResolver
from snapshots import FileSnapshotStore
from compare import compare_case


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
                out=StringIO()
                with redirect_stdout(out): rc=cli_main(["capture", self.spec["case_id"], "--data-dir", td, "--now", "2026-12-27T21:00:00+08:00"])
                self.assertEqual(rc, 2); self.assertIn("CWA_API_KEY", out.getvalue())

    def test_after_window_reports_exact_gap_and_before_window_noop(self):
        with tempfile.TemporaryDirectory() as td:
            client=_Client(); path=Path(td)/"obs.jsonl"
            before=capture_station_observations(self.spec, datetime.fromisoformat("2026-12-27T19:00:00+08:00"), client, path)
            self.assertEqual(before["status"], "NOOP_BEFORE_WINDOW")
            path.write_text(json.dumps({"station_id":"S1","obs_time":"2026-12-27T20:00:00+08:00"})+"\n")
            after=capture_station_observations(self.spec, datetime.fromisoformat("2026-12-28T06:00:00+08:00"), client, path)
            self.assertFalse(after["backfill_attempted"]); self.assertEqual(after["gap_count"], 9); self.assertEqual(client.calls, 0)

    def test_observation_outside_window_is_not_written(self):
        class OutOfWindow(_Client):
            def fetch_station_observations(self, **kwargs):
                return {"observations":[{"station_id":"S1","obs_time":"2026-12-28T06:00:00+08:00","variables":{}}]}
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"obs.jsonl"; capture_station_observations(self.spec, datetime.fromisoformat("2026-12-27T21:00:00+08:00"), OutOfWindow(), path)
            self.assertEqual(path.read_text(), "")

    def test_cli_jsonl_multi_and_single_feed_compare_and_review(self):
        with tempfile.TemporaryDirectory() as td:
            store=FileSnapshotStore(td); store.put_spec(self.spec)
            row={"case_id":self.spec["case_id"],"model":"gfs_seamless","location_key":f"case:{self.spec['case_id']}:elev_1314m","valid_time":"2026-12-27T20:00:00+08:00","station_id":"S1","variables":{"temperature_c":10,"relative_humidity_pct":70,"wind_speed_ms":2,"precipitation_mm":0}}
            row2=dict(row,valid_time="2026-12-27T21:00:00+08:00")
            store.put_if_absent({"case_id":self.spec["case_id"],"snapshot_id":self.spec["case_id"]+":D-0","slot":"D-0","forecast_rows":[row,row2]})
            path=Path(td)/"obs.jsonl"; path.write_text("\n".join(json.dumps({"station_id":"S1","obs_time":r["valid_time"],"data_status":"OBSERVED","variables":r["variables"]}) for r in (row,row2))+"\n")
            out=StringIO();
            with redirect_stdout(out): rc=cli_main(["compare",self.spec["case_id"],"--data-dir",td,"--observations",str(path)])
            result=json.loads(out.getvalue()); self.assertEqual(rc,0); self.assertGreaterEqual(result["scores"][0]["paired_rows"],2)
            out=StringIO();
            with redirect_stdout(out): rc=cli_main(["review",self.spec["case_id"],"--data-dir",td,"--observations",str(path)])
            self.assertEqual(rc,0); self.assertIn("sections",json.loads(out.getvalue()))
            path.write_text(json.dumps([json.loads(path.read_text())]) if False else json.dumps([{"station_id":"S1","obs_time":"2026-12-27T20:00:00+08:00","data_status":"OBSERVED","variables":row["variables"]}]))
            self.assertEqual(cli_main(["compare",self.spec["case_id"],"--data-dir",td,"--observations",str(path)]),0)

    def test_create_without_stations_has_pairings_and_empty_selection_fails(self):
        self.assertTrue(self.spec["representative_stations"]); self.assertTrue(self.spec["expected_pairings"])
        with patch("cases.select_representative_stations", return_value={"selected_stations":[]}):
            with self.assertRaises(ValueError): create_case("拉拉山巴陵鐵塔","2026-12-27",gazetteer=GazetteerResolver({"places":[{"name":"拉拉山巴陵鐵塔","latitude":24.68,"longitude":121.39,"elevation_m":1314,"county":"桃園市","town":"復興區","township_geocode":"68000130","source":"fixture"}]}),station_observations=[])

    def test_repo_evidence_create_uses_authoritative_township_and_writes_spec(self):
        with tempfile.TemporaryDirectory() as td:
            out=StringIO(); gaz=str(Path(__file__).parent.parent/"evidence/places.example.json")
            with redirect_stdout(out): rc=cli_main(["create","拉拉山巴陵鐵塔","2026-12-27","--gazetteer",gaz,"--data-dir",td])
            data=json.loads(out.getvalue()); self.assertEqual(rc,0); self.assertEqual(data["resolved"]["township_geocode"],"68000130"); self.assertTrue(data["representative_stations"]); self.assertTrue(data["expected_pairings"])

    def test_cli_create_no_station_fails_without_spec_file(self):
        with tempfile.TemporaryDirectory() as td:
            out=StringIO()
            empty=Path(td)/"empty.json"; empty.write_text("[]")
            with redirect_stdout(out): rc=cli_main(["create","拉拉山巴陵鐵塔","2026-12-27","--gazetteer",str(Path(__file__).parent.parent/"evidence/places.example.json"),"--stations",str(empty),"--data-dir",td])
            self.assertEqual(rc,2); self.assertFalse((Path(td)/"cases").exists()); self.assertIn("representative station",out.getvalue())

    def test_real_compare_reports_honest_wp07_station_result(self):
        spec=dict(self.spec); spec["expected_models"]=["gfs_seamless"]; spec["expected_pairings"]={"gfs_seamless":{f"case:{spec['case_id']}:elev_1314m":["S1"]}}
        rows=[]; obs=[]
        for i,hour in enumerate(range(20,24)):
            ts=f"2026-12-27T{hour:02d}:00:00+08:00"; vars={"temperature_c":10,"relative_humidity_pct":70,"wind_speed_ms":2,"precipitation_mm":0}
            rows.append({"case_id":spec["case_id"],"model":"gfs_seamless","location_key":f"case:{spec['case_id']}:elev_1314m","valid_time":ts,"variables":vars})
            obs.append({"case_id":spec["case_id"],"station_id":"S1","obs_time":ts,"valid_time":ts,"data_status":"OBSERVED","variables":vars})
        # make the fixture's expected set exactly these four hours
        spec["expected_hours"]=[x["valid_time"] for x in rows]
        result=compare_case(spec,[{"snapshot_id":"s","forecast_rows":rows}],obs)
        self.assertIn((result.get("wp07_report") or {}).get("status"),{"PASS","PARTIAL"})
        if result["status"] != "COMPLETE": self.assertTrue((result.get("wp07_report") or {}).get("pass_gate",{}).get("failure_reasons"))


if __name__ == "__main__": unittest.main()
