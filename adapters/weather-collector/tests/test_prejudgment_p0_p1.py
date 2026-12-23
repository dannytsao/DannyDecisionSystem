import json, os, tempfile, threading, unittest
import unittest.mock
from contextlib import redirect_stdout
from io import StringIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from app import WeatherCollectorService, create_server
from cases import create_case
import cases as cases_module
from geo import GazetteerResolver
from snapshots import FileSnapshotStore
from scheduler import due_slots, tick
from scoring import score_pairs, variable_score
from compare import compare_case
from review import build_review, CalibrationAdvisor
from cases_cli import main as cli_main

class P0P1Tests(unittest.TestCase):
    def setUp(self):
        self.place={"places":[{"name":"拉拉山巴陵鐵塔","aliases":["拉拉山巴陵鐵塔"],"latitude":24.684583,"longitude":121.395250,"elevation_m":1314,"county":"桃園市","town":"復興區","township_geocode":"10004070","source":"Wikipedia; OpenStreetMap","confirmed_by":"偉偉"}]}
        stations=[{"station_id":"S1","station_name":"fixture ridge","station_lat":24.684,"station_lon":121.395,"station_alt_m":1310,"data_status":"OBSERVED","variables":{"temperature_c":10}}]
        self.spec=create_case("拉拉山巴陵鐵塔","2026-12-27",gazetteer=GazetteerResolver(self.place),cwa_locations=[{"LocationName":"復興區","Geocode":"10004070"}],station_observations=stations)
    def test_ledger_snapshot_spec_and_rehash_tamper_all_fail(self):
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec); snap={"case_id":self.spec["case_id"],"snapshot_id":self.spec["case_id"]+":D-7","slot":"D-7","variables":{"temperature_c":1}}; st.put_if_absent(snap)
            self.assertFalse(st.put_if_absent(snap)); snap2=dict(snap,snapshot_id=self.spec["case_id"]+":D-3",slot="D-3"); st.put_if_absent(snap2); ledger=Path(d)/"cases"/self.spec["case_id"]/"ledger.jsonl"; original=ledger.read_text(); lines=original.splitlines(); first=json.loads(lines[0]); first["event_hash"]="tampered"; lines[0]=json.dumps(first); ledger.write_text("\n".join(lines)+"\n"); self.assertFalse(st.verify_case(self.spec["case_id"])); ledger.write_text(original); ledger.write_text("\n".join(lines[1:])+"\n"); self.assertFalse(st.verify_case(self.spec["case_id"])); ledger.write_text(original)
            path=Path(d)/"cases"/self.spec["case_id"]/"snapshots"/"D-7.json"; path.chmod(0o644); path.unlink(); self.assertFalse(st.verify_case(self.spec["case_id"]));
            st.put_if_absent(snap); spec_path=Path(d)/"cases"/self.spec["case_id"]/"spec.json"; spec_data=json.loads(spec_path.read_text()); spec_data["window_start"]="2026-12-27T12:00:00+08:00"; spec_path.chmod(0o644); spec_path.write_text(json.dumps(spec_data)); self.assertFalse(st.verify_case(self.spec["case_id"])); spec_path.write_text(json.dumps(self.spec));
            path.chmod(0o644); data=json.loads(path.read_text()); data["variables"]["temperature_c"]=99; from reliability import compute_content_hash; data["content_hash"]=compute_content_hash({k:v for k,v in data.items() if k!="content_hash"}); path.write_text(json.dumps(data)); self.assertFalse(st.verify_case(self.spec["case_id"])); ledger.write_text("not-json"); self.assertFalse(st.verify_case(self.spec["case_id"])); spec_path.write_text("not-json"); self.assertFalse(st.verify_case(self.spec["case_id"]))
    def test_score_alignment_sentinels_nan_and_linear_non_midpoint(self):
        f=[{"valid_time":"2026-12-27T20:00+08:00","station_id":"S1","variables":{"temperature_c":13,"relative_humidity_pct":70,"wind_speed_ms":2,"precipitation_mm":1}}, {"valid_time":"2026-12-27T21:00+08:00","station_id":"S1","variables":{"temperature_c":12}}, {"valid_time":"2026-12-27T22:00+08:00","station_id":"S1","variables":{"temperature_c":float("inf")}}]
        o=[{"valid_time":"2026-12-27T22:00+08:00","station_id":"S1","variables":{"temperature_c":12}}, {"valid_time":"2026-12-27T21:00+08:00","station_id":"S1","variables":{"temperature_c":-99}}, {"valid_time":"2026-12-27T20:00+08:00","station_id":"S1","variables":{"temperature_c":11,"relative_humidity_pct":72,"wind_speed_ms":2.5,"precipitation_mm":1.2}}]
        r=score_pairs(f,o); self.assertEqual(r["paired_rows"],3); self.assertEqual(r["variables"]["temperature_c"]["n_paired"],1); self.assertEqual(r["variables"]["temperature_c"]["mae"],2.0); self.assertEqual(r["cloud_cover"]["status"],"N/A"); self.assertEqual(variable_score(3,2),75.0); self.assertEqual(r["status"],"COMPLETE")
    def test_missing_observations_and_incomplete_wp07_never_complete(self):
        snap={"snapshot_id":"x","forecast_rows":[{"valid_time":"2026-12-27T20:00+08:00","variables":{"temperature_c":10}}]}
        self.assertEqual(compare_case(self.spec,[],[{}])["status"],"INCOMPLETE"); self.assertEqual(compare_case(self.spec,[snap],[])["status"],"INCOMPLETE"); self.assertEqual(compare_case(self.spec,[snap],[{"valid_time":"2026-12-27T20:00+08:00","variables":{"temperature_c":11}}])["status"],"INCOMPLETE")
    def test_station_selection_spec_and_review_sections(self):
        self.assertTrue(self.spec["representative_stations"]); self.assertEqual(self.spec["representative_stations"][0]["station_id"],"S1"); self.assertTrue(self.spec["expected_models"]); self.assertTrue(self.spec["expected_pairings"])
        review=build_review(self.spec,[{"case_id":"x","status":"COMPLETE","variables":{"temperature_c":{"mae":3,"bias":1,"score":50},"precipitation_mm":{"mae":3,"bias":1,"score":60}}}],outcomes={}); self.assertEqual(review["worst_variables"][0]["variable"],"precipitation_mm"); self.assertIn("precipitation_mm",review["improvement_suggestions"][0])
        for heading in ("誤差明細","錯最多的變數","模型比較","決策對錯","資料品質與缺口","改善建議","校準狀態"): self.assertIn(heading,review["markdown"])
        self.assertFalse(CalibrationAdvisor().advise([{"case_id":str(i),"status":"COMPLETE"} for i in range(29)])["weights_changed"])
    def test_selection_mutation_is_detected(self):
        original=cases_module.select_representative_stations
        cases_module.select_representative_stations=lambda *a,**k:{"selected_stations":[]}
        try:
            with self.assertRaises(ValueError): create_case("拉拉山巴陵鐵塔","2026-12-27",gazetteer=GazetteerResolver(self.place),cwa_locations=[{"LocationName":"復興區","Geocode":"10004070"}],station_observations=[{"station_id":"S1","station_lat":24.684,"station_lon":121.395,"station_alt_m":1310,"data_status":"OBSERVED","variables":{}}])
        finally: cases_module.select_representative_stations=original
    def test_timezone_missed_skip_and_repeat_tick(self):
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec); ws=datetime.fromisoformat(self.spec["window_start"]); self.assertEqual(self.spec["window_start"],"2026-12-27T20:00:00+08:00"); self.assertEqual(next(x["nominal_due_at"] for x in self.spec["schedule"] if x["slot"]=="D-0"),"2026-12-27T12:00:00+08:00"); self.assertEqual(due_slots(self.spec,ws-timedelta(hours=168))[0][1].utcoffset(),timedelta(hours=8)); st.append_event(self.spec["case_id"],{"type":"SNAPSHOT_MISSED","snapshot_id":self.spec["case_id"]+":D-7"}); calls=[]; out=tick(self.spec,st,ws-timedelta(hours=167),lambda *a:calls.append(1) or {}); self.assertFalse(calls); self.assertEqual(out,[])
    def test_corrupt_spec_or_ledger_tick_is_integrity_fail(self):
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec); case_dir=Path(d)/"cases"/self.spec["case_id"]; (case_dir/"ledger.jsonl").write_text("not-json"); self.assertEqual(tick(self.spec,st,datetime.fromisoformat(self.spec["window_start"]),lambda *a:{} )[0]["status"],"INTEGRITY_FAIL")
    def test_http_write_forbidden_public_coordinates_and_bad_id(self):
        with tempfile.TemporaryDirectory() as d:
            env={"DDS_DATA_DIR":d,"DDS_DB_PATH":str(Path(d)/"db.sqlite3"),"DDS_SATELLITE_DIR":str(Path(d)/"sat")}; svc=WeatherCollectorService(env=env); svc.case_store.put_spec(self.spec); srv=create_server(svc,host="127.0.0.1",port=0); threading.Thread(target=srv.serve_forever,daemon=True).start(); base=f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with urlopen(base+"/cases/"+self.spec["case_id"]) as r: body=r.read().decode()
                self.assertNotIn("24.684583",body); self.assertIn("24.685",body)
                with urlopen(base+"/cases/"+self.spec["case_id"]+"/export") as r: self.assertNotIn("121.395250",r.read().decode())
                with self.assertRaises(HTTPError) as e: urlopen(Request(base+"/cases",data=b"{}",method="POST"))
                self.assertEqual(e.exception.code,403)
                with self.assertRaises(HTTPError) as e: urlopen(base+"/cases/../../etc/passwd")
                self.assertIn(e.exception.code,(404,400))
                with self.assertRaises(HTTPError) as e: urlopen(base+"/cases/../snapshots")
                self.assertIn(e.exception.code,(404,400))
                with self.assertRaises(HTTPError) as e: urlopen(base+"/cases/..%2Fsnapshots")
                self.assertIn(e.exception.code,(404,400))
                with self.assertRaises(HTTPError) as e: urlopen(Request(base+"/cases/tick",data=b"{}",method="POST"))
                self.assertEqual(e.exception.code,403)
            finally: srv.shutdown(); srv.server_close()

    def test_cli_create_without_and_with_stations(self):
        with tempfile.TemporaryDirectory() as d:
            gaz=Path(d)/"places.json"; gaz.write_text(json.dumps(self.place,ensure_ascii=False)); stations=Path(d)/"stations.json"; stations.write_text(json.dumps([{"station_id":"S1","station_lat":24.684,"station_lon":121.395,"station_alt_m":1310,"data_status":"OBSERVED","variables":{}}]))
            with unittest.mock.patch.dict(os.environ,{},clear=True):
                no_dir=Path(d)/"no"; yes_dir=Path(d)/"yes"; no_dir.mkdir(); yes_dir.mkdir()
                with redirect_stdout(StringIO()) as out_no: cli_main(["create","拉拉山巴陵鐵塔","2026-12-27","--gazetteer",str(gaz),"--data-dir",str(no_dir)])
                with redirect_stdout(StringIO()) as out_yes: cli_main(["create","拉拉山巴陵鐵塔","2026-12-27","--gazetteer",str(gaz),"--cwa-locations",json.dumps([{"LocationName":"復興區","Geocode":"10004070"}]),"--stations",str(stations),"--data-dir",str(yes_dir)])
            self.assertEqual(json.loads(out_no.getvalue())["representative_stations"],[]); self.assertEqual(json.loads(out_yes.getvalue())["representative_stations"][0]["station_id"],"S1")

    def test_aggregate_complete_gate_dedup_and_buckets_and_calibration_counts(self):
        records=[{"case_id":"inc","timeliness":"ON_TIME","status":"INCOMPLETE","target_date":"2026-01-01","town":"a"},{"case_id":"p1","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-01-01","place_key":"p"},{"case_id":"p2","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-01-02","place_key":"p"},{"case_id":"t1","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-02-01","town":"t"},{"case_id":"t2","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-02-02","town":"t"},{"case_id":"n1","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-03-01","slot":"D-7"},{"case_id":"n2","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-03-04","slot":"D-3"},{"case_id":"n3","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-03-07","slot":"D-0"},{"case_id":"none1","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-04-01"},{"case_id":"none2","timeliness":"ON_TIME","status":"COMPLETE","target_date":"2026-04-02"}]
        agg=__import__('scoring').aggregate_scores(records); self.assertEqual(agg["independent_case_count"],7); self.assertEqual(agg["buckets"],{"D-7":1,"D-3":1,"D-0":1}); self.assertEqual(__import__('scoring').aggregate_scores([dict(case_id=str(i),timeliness="ON_TIME",status="COMPLETE",target_date=None) for i in range(29)])["independent_case_count"],29); self.assertEqual(CalibrationAdvisor().advise([dict(case_id=str(i),timeliness="ON_TIME",status="COMPLETE",target_date=None) for i in range(30)])["independent_case_count"],30); self.assertFalse(CalibrationAdvisor().advise([dict(case_id=str(i),timeliness="ON_TIME",status="COMPLETE",target_date=None) for i in range(30)])["weights_changed"])
