import tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from geo import GazetteerResolver, GeoResolutionError
from cases import create_case
from snapshots import FileSnapshotStore, IntegrityError
from scheduler import tick
from scoring import score_pairs, aggregate_scores
from review import build_review, CalibrationAdvisor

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
