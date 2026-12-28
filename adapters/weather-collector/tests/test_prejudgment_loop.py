import tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from geo import GazetteerResolver, GeoResolutionError
from cases import create_case
from snapshots import FileSnapshotStore, IntegrityError
from scheduler import tick
from scoring import score_pairs, aggregate_scores
from review import build_review, CalibrationAdvisor
from capture import capture_snapshot, FixtureCaptureClient
from compare import compare_case
from scoring import variable_score, WEIGHTS
from scheduler import tick

class PrejudgmentLoopTests(unittest.TestCase):
    def setUp(self):
        self.rows=[{"name":"拉拉山巴陵鐵塔","aliases":["拉拉山巴陵鐵塔"],"latitude":24.68,"longitude":121.42,"elevation_m":1800,"county":"桃園市","town":"復興區","township_geocode":"10004070","source":"FIXTURE_ONLY"}]
        self.spec=create_case("拉拉山巴陵鐵塔","2026-12-27",gazetteer=GazetteerResolver({"places":self.rows}),cwa_locations=[{"LocationName":"復興區","Geocode":"10004070"}])
    def test_case_and_geo_fail_closed(self):
        self.assertEqual(self.spec["resolved"]["geo_source"]["resolver"],"FIXTURE_ONLY")
        with self.assertRaises(GeoResolutionError): create_case("不存在","2026-12-27",gazetteer=GazetteerResolver({"places":self.rows}))
    def test_immutable_snapshot_and_late_catchup(self):
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec)
            ws=datetime.fromisoformat(self.spec["window_start"]); now=ws-timedelta(hours=166)
            out=tick(self.spec,st,now,lambda *_:{"variables":{"cloud_cover_pct":None}})
            self.assertEqual(out[0]["timeliness"],"LATE_CATCHUP"); self.assertEqual(st.list(self.spec["case_id"]),["D-7"])
            p=Path(d)/"cases"/self.spec["case_id"]/"snapshots"/"D-7.json"; p.chmod(0o644); p.write_text("{}")
            with self.assertRaises(IntegrityError): st.get(self.spec["case_id"]+":D-7")
    def test_scoring_na_and_calibration_gate(self):
        result=score_pairs([{"variables":{"temperature_c":20}}],[{"variables":{"temperature_c":21}}]); self.assertEqual(result["status"],"INCOMPLETE"); self.assertIsNone(result["variables"].get("cloud_cover_pct"))
        self.assertEqual(aggregate_scores([])["status"],"INSUFFICIENT_CASES"); self.assertFalse(CalibrationAdvisor().advise([])["weights_changed"])
        report=build_review(self.spec,[result]); self.assertEqual(report["sections"][0],"案例摘要")

    def test_three_slots_capture_all_variables_and_decision(self):
        payload={"D-7":{"variables":{"cloud_cover_pct":20,"precipitation_mm":0.1,"wind_speed_ms":2,"temperature_c":12,"relative_humidity_pct":70},"models":{"gfs_seamless":[{"variables":{"cloud_cover_pct":20}}],"ecmwf_ifs025":[{"variables":{"cloud_cover_pct":22}}]}},
                 "D-3":{"variables":{"cloud_cover_pct":40,"precipitation_mm":0.0,"wind_speed_ms":1,"temperature_c":13,"relative_humidity_pct":65},"models":{"gfs_seamless":[{"variables":{"cloud_cover_pct":40}}],"ecmwf_ifs025":[{"variables":{"cloud_cover_pct":42}}]}},
                 "D-0":{"variables":{"cloud_cover_pct":70,"precipitation_mm":1.0,"wind_speed_ms":4,"temperature_c":10,"relative_humidity_pct":90},"models":{"gfs_seamless":[{"variables":{"cloud_cover_pct":70}}],"ecmwf_ifs025":[{"variables":{"cloud_cover_pct":72}}]}}}
        client=FixtureCaptureClient(payload); ws=datetime.fromisoformat(self.spec["window_start"])
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec)
            for slot, lead in (("D-7",168),("D-3",72),("D-0",8)):
                now=ws-timedelta(hours=lead)
                tick(self.spec,st,now,lambda s,sl,at,t:capture_snapshot(s,sl,at,client))
            self.assertEqual(st.list(self.spec["case_id"]),["D-0","D-3","D-7"])
            for slot in ("D-7","D-3","D-0"):
                snap=st.get(self.spec["case_id"]+":"+slot)
                self.assertEqual(set(("cloud_cover_pct","precipitation_mm","wind_speed_ms","temperature_c","relative_humidity_pct")),set(snap["variables"]))
                self.assertIn(snap["decision"]["decision_class"],("GO","HOLD","NO-GO")); self.assertEqual(snap["timeliness"],"ON_TIME")

    def test_late_not_in_on_time_aggregate_and_compare_reproducible(self):
        records=[{"case_id":"a","timeliness":"ON_TIME","status":"COMPLETE"},{"case_id":"b","timeliness":"LATE_CATCHUP","status":"COMPLETE"}]
        agg=aggregate_scores(records); self.assertEqual(agg["independent_case_count"],1); self.assertEqual(agg["status"],"INSUFFICIENT_CASES")
        snaps=[{"snapshot_id":"x","timeliness":"ON_TIME","forecast_rows":[{"variables":{"temperature_c":10,"relative_humidity_pct":50,"wind_speed_ms":2,"precipitation_mm":0.1}}]}]
        obs=[{"variables":{"temperature_c":11,"relative_humidity_pct":55,"wind_speed_ms":2.2,"precipitation_mm":0.2}}]
        a=compare_case(self.spec,snaps,obs); b=compare_case(self.spec,snaps,obs); self.assertEqual(a,b); self.assertEqual(a["status"],"COMPLETE")

    def test_tolerance_decay_weighted_and_cloud_na(self):
        self.assertEqual(variable_score(2.0,2.0),100.0); self.assertEqual(variable_score(6.0,2.0),0.0); self.assertEqual(variable_score(4.0,2.0),50.0)
        f={"variables":{"cloud_cover_pct":20,"precipitation_mm":1.0,"wind_speed_ms":3.0,"temperature_c":14.0,"relative_humidity_pct":70.0}}
        o={"variables":{"cloud_cover_pct":20,"precipitation_mm":1.5,"wind_speed_ms":4.5,"temperature_c":16.0,"relative_humidity_pct":80.0}}
        r=score_pairs([f],[o]); self.assertEqual(r["cloud_cover"]["status"],"N/A"); self.assertEqual(r["variables"]["precipitation_mm"]["score"],100.0); self.assertAlmostEqual(r["weight_coverage"],1.0)
        r2=score_pairs([{"variables":{k:v for k,v in f["variables"].items() if k not in ("cloud_cover_pct","precipitation_mm")}}],[o]); self.assertIn("cloud_cover_pct",r2["unscored_variables"]); self.assertLess(r2["weight_coverage"],1.0)

    def test_station_id_observations_pair_and_elevation_correct_temperature(self):
        snap=[{"snapshot_id":"x","timeliness":"ON_TIME","forecast_rows":[{
            "model":"ecmwf_ifs025","location_key":f"case:{self.spec['case_id']}:elev_1314m",
            "valid_time":"2026-12-27T20:00:00+08:00",
            "variables":{"temperature_c":10.0,"relative_humidity_pct":50.0,"wind_speed_ms":2.0,"precipitation_mm":0.1},
        }]}]
        spec=dict(self.spec); spec["resolved"]=dict(spec["resolved"], elevation_m=1314.0)
        spec["expected_pairings"]={"ecmwf_ifs025":{f"case:{spec['case_id']}:elev_1314m":["S1"]}}
        obs=[{"case_id":spec["case_id"],"station_id":"S1","obs_time":"2026-12-27T20:00:00+08:00",
              "station_alt_m":24.0,"data_status":"OBSERVED",
              "variables":{"temperature_c":18.4,"relative_humidity_pct":50.0,"wind_speed_ms":2.0,"precipitation_mm":0.1}}]
        result=compare_case(spec,snap,obs); score=result["scores"][0]
        self.assertEqual(score["paired_rows"],1)
        self.assertGreater(score["variables"]["temperature_c"]["score"],0.0)
        self.assertAlmostEqual(score["temperature_adjustment"]["lapse_rate_c_per_km"],6.5)

    def test_integrity_reverse_probe_and_fixed_review_sections(self):
        with tempfile.TemporaryDirectory() as d:
            st=FileSnapshotStore(d); st.put_spec(self.spec); st.put_if_absent({"case_id":self.spec["case_id"],"snapshot_id":self.spec["case_id"]+":D-7","slot":"D-7","variables":{}})
            p=Path(d)/"cases"/self.spec["case_id"]/"snapshots"/"D-7.json"; p.chmod(0o644); p.write_text('{"case_id":"x"}')
            self.assertFalse(st.verify_case(self.spec["case_id"]));
        self.assertFalse(CalibrationAdvisor().advise([{"case_id":str(i),"status":"COMPLETE"} for i in range(29)])["weights_changed"])
        report=build_review(self.spec,[]); self.assertEqual(report["sections"],["案例摘要","分數表","誤差明細","錯最多的變數","模型比較","決策對錯","資料品質與缺口","改善建議","校準狀態"])
