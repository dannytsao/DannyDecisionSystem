#!/usr/bin/env python3
"""Offline case loop CLI; network acquisition is intentionally injectable."""
from __future__ import annotations
import argparse, json, os
from datetime import datetime, timezone
from pathlib import Path
from cases import create_case
from snapshots import FileSnapshotStore
def main(argv=None):
    p=argparse.ArgumentParser(); sub=p.add_subparsers(dest="cmd",required=True)
    c=sub.add_parser("create"); c.add_argument("place"); c.add_argument("date"); c.add_argument("--gazetteer",required=True); c.add_argument("--cwa-locations",default="[]")
    s=sub.add_parser("show"); s.add_argument("case_id"); s.add_argument("--data-dir",default="data")
    t=sub.add_parser("tick"); t.add_argument("--data-dir",default="data"); t.add_argument("--now")
    e=sub.add_parser("export"); e.add_argument("case_id"); e.add_argument("--data-dir",default="data")
    a=p.parse_args(argv); store=FileSnapshotStore(os.environ.get("DDS_DATA_DIR",getattr(a,"data_dir","data")))
    if a.cmd=="create":
        spec=create_case(a.place,a.date,gazetteer=__import__('geo').GazetteerResolver(a.gazetteer),cwa_locations=json.loads(a.cwa_locations)); store.put_spec(spec); print(json.dumps(spec,ensure_ascii=False,indent=2)); return 0
    if a.cmd=="show": print(json.dumps(store.get_spec(a.case_id),ensure_ascii=False,indent=2)); return 0
    if a.cmd=="export":
        out={"spec":store.get_spec(a.case_id),"snapshots":[store.get(a.case_id+":"+x) for x in store.list(a.case_id)],"events":store.read_events(a.case_id)}; print(json.dumps(out,ensure_ascii=False,indent=2)); return 0
    if a.cmd=="tick": print(json.dumps({"status":"NO_CAPTURE_FUNCTION_CONFIGURED","now":a.now or datetime.now(timezone.utc).isoformat()},ensure_ascii=False)); return 0
if __name__=="__main__": raise SystemExit(main())
