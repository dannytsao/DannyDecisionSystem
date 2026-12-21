from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from cases import LEADS

def due_slots(spec, now: datetime):
    tz=timezone(timedelta(hours=8))
    if now.tzinfo is None: now=now.replace(tzinfo=tz)
    now=now.astimezone(tz); ws=datetime.fromisoformat(spec["window_start"])
    if ws.tzinfo is None: ws=ws.replace(tzinfo=tz)
    ws=ws.astimezone(tz)
    return [(s,ws-timedelta(hours=h)) for s,h in LEADS.items() if now >= ws-timedelta(hours=h)]

def tick(spec, store, now: datetime, capture: Callable[[dict,str,datetime,str],dict], on_time_grace=timedelta(minutes=60)):
    if not store.verify_case(spec["case_id"]):
        return [{"status":"INTEGRITY_FAIL","case_id":spec["case_id"]}]
    tz=timezone(timedelta(hours=8)); now=now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)
    ws=datetime.fromisoformat(spec["window_start"]); ws=ws.replace(tzinfo=tz) if ws.tzinfo is None else ws.astimezone(tz); results=[]
    missed={e.get("snapshot_id") for e in store.read_events(spec["case_id"]) if e.get("type")=="SNAPSHOT_MISSED"}
    for slot,due in due_slots(spec,now):
        sid=spec["case_id"]+":"+slot
        if slot in store.list(spec["case_id"]) or sid in missed: continue
        next_due=min((x for s,x in due_slots(spec,now+timedelta(days=30)) if x>due),default=ws)
        late=now-due>on_time_grace
        if late and now>=next_due:
            store.append_event(spec["case_id"],{"type":"SNAPSHOT_MISSED","snapshot_id":sid}); results.append({"slot":slot,"status":"MISSED"}); continue
        snap=capture(spec,slot,now,"LATE_CATCHUP" if late else "ON_TIME")
        snap.update({"case_id":spec["case_id"],"snapshot_id":sid,"slot":slot,"nominal_due_at":due.isoformat(),"captured_at":now.isoformat(),"timeliness":"LATE_CATCHUP" if late else "ON_TIME","lateness_seconds":max(0,(now-due).total_seconds()),"actual_lead_hours":(ws-now).total_seconds()/3600})
        store.put_if_absent(snap); results.append(snap)
    return results
