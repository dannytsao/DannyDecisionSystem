#!/usr/bin/env python3
"""Offline case loop CLI; network acquisition is intentionally injectable."""
from __future__ import annotations
import argparse, json, os
from datetime import datetime, timezone
from pathlib import Path
from cases import create_case
from snapshots import FileSnapshotStore
from scheduler import tick as scheduler_tick
from capture import capture_snapshot, FixtureCaptureClient, capture_station_observations
from compare import compare_case
from review import build_review
def _load_observations(path):
    text=Path(path).read_text(encoding="utf-8").strip()
    if not text: return []
    data=json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict): data=[data]
    if not isinstance(data,list) or not all(isinstance(x,dict) for x in data): raise ValueError("observations must be objects")
    return data
def main(argv=None):
    p=argparse.ArgumentParser(); sub=p.add_subparsers(dest="cmd",required=True)
    c=sub.add_parser("create"); c.add_argument("place"); c.add_argument("date"); c.add_argument("--gazetteer",required=True); c.add_argument("--cwa-locations",default="[]"); c.add_argument("--stations",default=None); c.add_argument("--live-cwa",action="store_true",help="fetch authenticated automatic stations for representative-station selection"); c.add_argument("--data-dir",default="data")
    s=sub.add_parser("show"); s.add_argument("case_id"); s.add_argument("--data-dir",default="data")
    t=sub.add_parser("tick"); t.add_argument("--data-dir",default="data"); t.add_argument("--now")
    k=sub.add_parser("capture"); k.add_argument("case_id"); k.add_argument("--data-dir",default="data"); k.add_argument("--now")
    e=sub.add_parser("export"); e.add_argument("case_id"); e.add_argument("--data-dir",default="data")
    x=sub.add_parser("compare"); x.add_argument("case_id"); x.add_argument("--data-dir",default="data"); x.add_argument("--observations",required=True); x.add_argument("--outcomes")
    v=sub.add_parser("review"); v.add_argument("case_id"); v.add_argument("--data-dir",default="data"); v.add_argument("--observations",required=True); v.add_argument("--outcomes")
    a=p.parse_args(argv); store=FileSnapshotStore(os.environ.get("DDS_DATA_DIR",getattr(a,"data_dir","data")))
    if a.cmd=="create":
        locations = json.loads(a.cwa_locations)
        cwa_client = __import__('cwa').CWAClient() if a.live_cwa else None
        stations_path=a.stations or str(Path(__file__).parent/"evidence/stations.example.json")
        stations=json.loads(Path(stations_path).read_text()) if not a.live_cwa else None
        try:
            spec=create_case(a.place,a.date,gazetteer=__import__('geo').GazetteerResolver(a.gazetteer),cwa_locations=locations or None,station_observations=stations, cwa_client=cwa_client)
        except (ValueError, RuntimeError) as exc:
            print(json.dumps({"status":"ERROR","error":str(exc)},ensure_ascii=False)); return 2
        if not spec.get("representative_stations") or not spec.get("expected_pairings"):
            print(json.dumps({"status":"ERROR","error":"no representative stations selected"},ensure_ascii=False)); return 2
        store.put_spec(spec); print(json.dumps(spec,ensure_ascii=False,indent=2)); return 0
    if a.cmd=="show": print(json.dumps(store.get_spec(a.case_id),ensure_ascii=False,indent=2)); return 0
    if a.cmd=="export":
        out={"spec":store.get_spec(a.case_id),"snapshots":[store.get(a.case_id+":"+x) for x in store.list(a.case_id)],"events":store.read_events(a.case_id)}; print(json.dumps(out,ensure_ascii=False,indent=2)); return 0
    if a.cmd=="tick":
        fixture_path=os.environ.get("DDS_CAPTURE_FIXTURE")
        if not fixture_path: print(json.dumps({"status":"NO_CAPTURE_FIXTURE_CONFIGURED","now":a.now or datetime.now(timezone.utc).isoformat()},ensure_ascii=False)); return 0
        case_dirs=sorted(p for p in (store.root/"cases").glob("*") if p.is_dir()) if (store.root/"cases").exists() else []
        if not case_dirs: print(json.dumps({"status":"NO_CASES"})); return 0
        client=FixtureCaptureClient(json.loads(Path(fixture_path).read_text(encoding="utf-8")))
        now=datetime.fromisoformat(a.now) if a.now else datetime.now(timezone.utc)
        out=[]
        for case_dir in case_dirs:
            spec=store.get_spec(case_dir.name); out.extend(scheduler_tick(spec,store,now,lambda s,slot,at,timing:capture_snapshot(s,slot,at,client)))
        print(json.dumps(out,ensure_ascii=False,indent=2)); return 0
    if a.cmd=="capture":
        from config import get_cwa_api_key
        key, env_name = get_cwa_api_key()
        if not key:
            print(json.dumps({"status":"ERROR","error":"missing CWA_API_KEY (or CWA_AUTHORIZATION)"},ensure_ascii=False)); return 2
        spec=store.get_spec(a.case_id); now=datetime.fromisoformat(a.now) if a.now else datetime.now(timezone.utc)
        client=__import__('cwa').CWAClient()
        archive=store.root/"cases"/a.case_id/"observations.jsonl"
        print(json.dumps(capture_station_observations(spec,now,client,archive),ensure_ascii=False,indent=2)); return 0
    if a.cmd in ("compare", "review"):
        spec=store.get_spec(a.case_id); snaps=[store.get(a.case_id+":"+x) for x in store.list(a.case_id)]
        outcomes=json.loads(Path(a.outcomes).read_text(encoding="utf-8")) if a.outcomes else None
        result=compare_case(spec,snaps,_load_observations(a.observations), outcomes=outcomes)
        if a.cmd=="review": result=build_review(spec,result.get("scores",[]), outcomes=outcomes);
        print(json.dumps(result,ensure_ascii=False,indent=2)); return 0
if __name__=="__main__": raise SystemExit(main())
