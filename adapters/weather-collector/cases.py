"""Case creation and deterministic identity."""
from __future__ import annotations
import hashlib, json
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional
from config import TargetLocation
from geo import ResolvedPlace, resolve_place, GeoResolutionError
from stations import select_representative_stations
from reliability import compute_content_hash
from cwa import township_dataset_ids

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
def create_case(place: str, target_date: str|datetime, *, gazetteer=None, online=None, elevation_provider=None, cwa_locations=None, station_observations: Optional[list[dict]] = None, cwa_client=None, expected_models=None, expected_pairings=None, window_start_hour=20, window_end_hour=5, case_id=None) -> dict[str,Any]:
    dt=datetime.fromisoformat(target_date) if isinstance(target_date,str) else target_date
    if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone(timedelta(hours=8)))
    cid = case_id or _id(place, dt)
    rp=resolve_place(place,gazetteer=gazetteer,online=online,elevation_provider=elevation_provider,cwa_locations=cwa_locations if cwa_locations is not None else None)
    cwa_datasets = township_dataset_ids(rp.county)
    if cwa_locations is not None and not any((x.get("LocationName") or x.get("town") or x.get("town_name")) == rp.town for x in cwa_locations):
        raise GeoResolutionError("TOWNSHIP_NOT_IN_CWA", [rp.__dict__])
    # Production case creation can inject a CWA client; fixture callers pass
    # the already-normalized lists above and never need network access.
    if cwa_client is not None:
        if station_observations is None:
            station_observations = cwa_client.fetch_station_observations(case_id=cid).get("observations", [])
        if cwa_locations is None:
            index = cwa_client.fetch_township_locations(dataset_id=cwa_datasets["week"])
            cwa_locations = index.get("locations", [])
            if not any((x.get("LocationName") or x.get("town")) == rp.town for x in cwa_locations):
                raise ValueError(f"township not present in CWA dataset: {rp.town}")
    target=TargetLocation(cid,place,rp.county,rp.town,rp.latitude,rp.longitude,rp.elevation_m,"private_exact","geo")
    # Library callers may intentionally construct an unresolved draft with no observations;
    # the CLI supplies the authoritative offline station table and fails closed before writing.
    sel=select_representative_stations(target,station_observations or [])
    if station_observations is not None and not sel["selected_stations"]: raise ValueError("representative station selection returned no station")
    ws=dt.replace(hour=window_start_hour,minute=0,second=0,microsecond=0); we=(dt+timedelta(days=1)).replace(hour=window_end_hour,minute=0,second=0,microsecond=0)
    stations=sel["selected_stations"]; models=tuple(expected_models or ("gfs_seamless","ecmwf_ifs025",f"cwa_{cwa_datasets['short']}",f"cwa_{cwa_datasets['week']}")); point_key=f"case:{cid}:elev_{round(rp.elevation_m)}m"; location_keys=[point_key]
    township_key=f"township:{rp.township_geocode}:{rp.town}"
    if rp.township_geocode: location_keys.append(township_key)
    pairings=expected_pairings or {m:{point_key:[s["station_id"] for s in stations]} for m in models if not m.startswith("cwa_")}
    if not expected_pairings:
        township_stations=[s["station_id"] for s in stations if (s.get("town") == rp.town and str(s.get("geocode") or s.get("township_geocode") or s.get("town_code")) == str(rp.township_geocode))]
        for dataset in (cwa_datasets["short"], cwa_datasets["week"]):
            pairings[f"cwa_{dataset}"]={township_key:township_stations}
    expected_hours=[]; cursor=ws
    while cursor <= we:
        expected_hours.append(cursor.isoformat()); cursor += timedelta(hours=1)
    spec={"case_id":cid,"place_query":place,"target_date":dt.date().isoformat(),"window_start":ws.isoformat(),"window_end":we.isoformat(),"resolved":asdict(rp),"representative_stations":stations,"cwa_datasets":cwa_datasets,"expected_models":list(models),"expected_location_keys":location_keys,"expected_pairings":pairings,"expected_hours":expected_hours,"schedule":[{"slot":s,"lead_h":h,"nominal_due_at":(ws-timedelta(hours=h)).isoformat()} for s,h in LEADS.items()]}
    spec["spec_hash"]=compute_content_hash(spec); return spec
