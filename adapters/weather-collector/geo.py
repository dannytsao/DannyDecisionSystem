"""Offline-first place resolution primitives for prejudgment cases."""
from __future__ import annotations
import json, math
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import quote
from urllib.request import Request, urlopen
from reliability import compute_content_hash, fetch_with_retry

class GeoResolutionError(ValueError):
    def __init__(self, reason: str, candidates: Optional[list[dict[str, Any]]] = None):
        self.reason, self.candidates = reason, candidates or []
        super().__init__(reason if not self.candidates else f"{reason}: {self.candidates}")

@dataclass(frozen=True)
class ResolvedPlace:
    query: str; latitude: float; longitude: float; elevation_m: float
    county: str; town: str; township_geocode: str
    geo_source: dict[str, Any]; elevation_source: dict[str, Any]
    confidence: str = "EXACT"
    def public_metadata(self) -> dict[str, Any]:
        return {"query": self.query, "latitude": round(self.latitude,3), "longitude": round(self.longitude,3),
                "elevation_m": round(self.elevation_m,1), "county": self.county, "town": self.town,
                "township_geocode": self.township_geocode, "confidence": self.confidence}

class GazetteerResolver:
    def __init__(self, source: Mapping[str, Any] | str):
        if isinstance(source, str):
            with open(source, encoding="utf-8") as handle: source = json.load(handle)
        rows = source.get("places", source) if isinstance(source, Mapping) else source
        if isinstance(rows, Mapping): rows = list(rows.values())
        self.rows = []
        for row in rows or []:
            if not row.get("source") or row.get("latitude") is None or row.get("longitude") is None:
                raise GeoResolutionError("INVALID_GAZETTEER_ENTRY")
            self.rows.append(dict(row))
    def resolve(self, query: str) -> list[dict[str, Any]]:
        q = query.strip().casefold()
        return [r for r in self.rows if q == str(r.get("name","")).casefold() or q in [str(x).casefold() for x in r.get("aliases",[])]]

class NominatimResolver:
    def __init__(self, urlopen_fn: Optional[Callable[..., Any]] = None, base_url: str = "https://nominatim.openstreetmap.org/search"):
        self.urlopen_fn, self.base_url = urlopen_fn or urlopen, base_url
    def resolve(self, query: str) -> list[dict[str, Any]]:
        req = Request(self.base_url + "?q=" + quote(query) + "&format=jsonv2&limit=5", headers={"User-Agent":"DDS-weather-collector/1.0"})
        with self.urlopen_fn(req, timeout=20) as response: raw = response.read()
        return [{"name": x.get("display_name", query), "latitude": float(x["lat"]), "longitude": float(x["lon"]),
                 "county": x.get("address",{}).get("county", ""), "town": x.get("address",{}).get("town") or x.get("address",{}).get("municipality", ""),
                 "source":"nominatim", "raw":x} for x in json.loads(raw.decode("utf-8"))]

def _distance(a,b):
    p1,p2=math.radians(a[0]),math.radians(b[0]); dp=math.radians(b[0]-a[0]); dl=math.radians(b[1]-a[1]); h=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return 6371*2*math.asin(math.sqrt(min(1,h)))

def resolve_place(query: str, *, gazetteer: Optional[GazetteerResolver] = None, online: Optional[NominatimResolver] = None,
                  elevation_provider: Optional[Callable[[float,float], Any]] = None, cwa_locations: Optional[Iterable[Mapping[str, Any]]] = None) -> ResolvedPlace:
    candidates = gazetteer.resolve(query) if gazetteer else []
    if not candidates and online: candidates = online.resolve(query)
    if not candidates: raise GeoResolutionError("NOT_FOUND", [])
    if len(candidates) > 1 and _distance((float(candidates[0]["latitude"]),float(candidates[0]["longitude"])), (float(candidates[1]["latitude"]),float(candidates[1]["longitude"]))) > 2:
        raise GeoResolutionError("AMBIGUOUS", candidates)
    row = candidates[0]; county, town = row.get("county",""), row.get("town","")
    matches = list(cwa_locations or [])
    matching = [x for x in matches if (x.get("LocationName") or x.get("town") or x.get("town_name")) == town]
    if matches and not matching: raise GeoResolutionError("TOWNSHIP_NOT_IN_CWA", candidates)
    geo = {"resolver": row.get("source","gazetteer"), "retrieved_at": datetime.now(timezone.utc).isoformat(), "raw_sha256": compute_content_hash(row), "license_note": row.get("license_note","")}
    elev = row.get("elevation_m")
    if elev is None and elevation_provider: elev = elevation_provider(float(row["latitude"]), float(row["longitude"]))
    if elev is None: raise GeoResolutionError("ELEVATION_UNAVAILABLE", candidates)
    geocode = str((matching[0].get("Geocode") or matching[0].get("geocode") or row.get("township_geocode") or "")) if matching else str(row.get("township_geocode") or "")
    return ResolvedPlace(query,float(row["latitude"]),float(row["longitude"]),float(elev),county,town,geocode,geo,{"provider":row.get("elevation_provider","fixture"),"retrieved_at":datetime.now(timezone.utc).isoformat()})
