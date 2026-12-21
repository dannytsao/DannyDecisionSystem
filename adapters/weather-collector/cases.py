"""Case creation and deterministic identity."""
from __future__ import annotations
import hashlib, json
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional
from config import TargetLocation
from geo import ResolvedPlace, resolve_place
from stations import select_representative_stations

LEADS={"D-7":168,"D-3":72,"D-0":8}
@dataclass(frozen=True)
class CaseSpec:
    case_id: str
    place_query: str
    target_date: str
    window_start: str
    window_end: str
    resolved: dict[str, Any]
    representative_stations: list[dict[str, Any]]
    schedule: list[dict[str, Any]]
    spec_hash: str = ""
    def to_dict(self): return asdict(self)
def _id(place,date): return "DDS-PJ-"+date.strftime("%Y%m%d")+"-"+hashlib.sha256(place.encode()).hexdigest()[:6]
def create_case(place: str, target_date: str|datetime, *, gazetteer=None, online=None, elevation_provider=None, cwa_locations=None, station_observations: Optional[list[dict]] = None, window_start_hour=20, window_end_hour=5, case_id=None) -> dict[str,Any]:
    dt=datetime.fromisoformat(target_date) if isinstance(target_date,str) else target_date
    if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone(timedelta(hours=8)))
    rp=resolve_place(place,gazetteer=gazetteer,online=online,elevation_provider=elevation_provider,cwa_locations=cwa_locations)
    cid=case_id or _id(place,dt)
    target=TargetLocation(cid,place,rp.county,rp.town,rp.latitude,rp.longitude,rp.elevation_m,"private_exact","geo")
    sel=select_representative_stations(target,station_observations or [])
    ws=dt.replace(hour=window_start_hour,minute=0,second=0,microsecond=0); we=(dt+timedelta(days=1)).replace(hour=window_end_hour,minute=0,second=0,microsecond=0)
    spec={"case_id":cid,"place_query":place,"target_date":dt.date().isoformat(),"window_start":ws.isoformat(),"window_end":we.isoformat(),"resolved":asdict(rp),"representative_stations":sel["selected_stations"],"cwa_datasets":{},"expected_models":[],"expected_location_keys":[],"expected_pairings":{},"schedule":[{"slot":s,"lead_h":h,"nominal_due_at":(ws-timedelta(hours=h)).isoformat()} for s,h in LEADS.items()]}
    spec["spec_hash"]=hashlib.sha256(json.dumps(spec,sort_keys=True,ensure_ascii=False).encode()).hexdigest(); return spec
