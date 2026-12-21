from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from cases import LEADS

def due_slots(spec, now: datetime):
    if now.tzinfo is None: now=now.replace(tzinfo=timezone.utc)
    return [(s,datetime.fromisoformat(spec["window_start"])-timedelta(hours=h)) for s,h in LEADS.items() if now >= datetime.fromisoformat(spec["window_start"])-timedelta(hours=h)]

def tick(spec, store, now: datetime, capture: Callable[[dict,str,datetime,str],dict], on_time_grace=timedelta(minutes=60)):
    ws=datetime.fromisoformat(spec["window_start"]); results=[]
    for slot,due in due_slots(spec,now):
        sid=spec["case_id"]+":"+slot
        if slot in store.list(spec["case_id"]): continue
        next_due=min((x for s,x in due_slots(spec,now+timedelta(days=30)) if x>due),default=ws)
        late=now-due>on_time_grace
        if late and now>=next_due:
            store.append_event(spec["case_id"],{"type":"SNAPSHOT_MISSED","snapshot_id":sid}); results.append({"slot":slot,"status":"MISSED"}); continue
        snap=capture(spec,slot,now,"LATE_CATCHUP" if late else "ON_TIME")
        snap.update({"case_id":spec["case_id"],"snapshot_id":sid,"slot":slot,"nominal_due_at":due.isoformat(),"captured_at":now.isoformat(),"timeliness":"LATE_CATCHUP" if late else "ON_TIME","lateness_seconds":max(0,(now-due).total_seconds()),"actual_lead_hours":(ws-now).total_seconds()/3600})
        store.put_if_absent(snap); results.append(snap)
    return results
