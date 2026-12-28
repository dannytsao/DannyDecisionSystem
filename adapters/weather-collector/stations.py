"""WP-02: Representative station selection with horizontal distance, elevation delta, and variable audit."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from config import TargetLocation


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(min(1.0, a)))


def available_variables(variables: Dict[str, Any]) -> List[str]:
    return sorted(k for k, v in (variables or {}).items() if v is not None)


def select_representative_stations(
    target: TargetLocation,
    observations: List[Dict[str, Any]],
    *,
    max_distance_km: float = 20.0,
    max_stations: int = 8,
    include_synoptic_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Rank nearby CWA stations by distance and elevation match, flagging sensor dropouts.

    Selection strategy for mountain/hillside astronomy POIs:
    1. Nearest same-elevation-band station (|delta_alt| <= 300m, distance <= 15km) -> primary_elevation_match
    2. Nearest geographic station in same township/valley -> nearest_local_station
    3. Flanking higher/lower stations to capture valley fog vs ridge clearing -> flanking_reference
    4. Nearest manned synoptic station (for archive continuity & visibility/sunshine) -> synoptic_reference
    """
    synoptic_set = set(include_synoptic_ids or ["467280", "467490", "467571"])
    candidates: List[Dict[str, Any]] = []

    for obs in observations:
        lat = obs.get("station_lat")
        lon = obs.get("station_lon")
        if lat is None or lon is None:
            continue
        dist_km = haversine_km(target.latitude, target.longitude, float(lat), float(lon))
        sid = obs["station_id"]
        if dist_km > max_distance_km and sid not in synoptic_set:
            continue

        alt_m = obs.get("station_alt_m")
        elev_diff_m = round(float(alt_m) - target.elevation_m, 1) if alt_m is not None else None
        avail = available_variables(obs.get("variables") or {})
        missing = sorted(k for k, v in (obs.get("variables") or {}).items() if v is None)

        # Combined terrain penalty: 1 km horizontal ~ 100 m vertical lapse/microclimate sensitivity
        terrain_score = dist_km + (abs(elev_diff_m) / 100.0 if elev_diff_m is not None else 5.0)
        if obs.get("data_status") != "OBSERVED":
            terrain_score += 50.0  # Demote offline/sentinel-only stations

        candidates.append(
            {
                "station_id": sid,
                "station_name": obs.get("station_name"),
                "dataset_id": obs.get("dataset_id"),
                "county": obs.get("county"),
                "town": obs.get("town"),
                "geocode": obs.get("geocode") or obs.get("township_geocode") or obs.get("town_code"),
                "station_lat": round(float(lat), 5),
                "station_lon": round(float(lon), 5),
                "station_alt_m": alt_m,
                "distance_km": round(dist_km, 2),
                "elevation_diff_m": elev_diff_m,
                "abs_elevation_diff_m": abs(elev_diff_m) if elev_diff_m is not None else None,
                "terrain_match_score": round(terrain_score, 2),
                "obs_time": obs.get("obs_time"),
                "data_status": obs.get("data_status"),
                "available_variables": avail,
                "missing_variables": missing,
                "latest_sample": obs.get("variables"),
            }
        )

    valid_local = [
        c for c in candidates
        if c["distance_km"] <= max_distance_km and c["data_status"] == "OBSERVED"
    ]
    offline_local = [
        c for c in candidates
        if c["distance_km"] <= max_distance_km and c["data_status"] != "OBSERVED"
    ]

    valid_local.sort(key=lambda c: (c["terrain_match_score"], c["distance_km"]))

    selected: List[Dict[str, Any]] = []
    seen_ids = set()

    # 1. Best terrain/elevation match
    if valid_local:
        best = dict(valid_local[0])
        best["selection_role"] = "primary_elevation_match"
        selected.append(best)
        seen_ids.add(best["station_id"])

    # 2. Nearest geographic station (often valley floor)
    by_dist = sorted(valid_local, key=lambda c: c["distance_km"])
    for c in by_dist:
        if c["station_id"] not in seen_ids:
            item = dict(c)
            item["selection_role"] = "nearest_geographic_station"
            selected.append(item)
            seen_ids.add(item["station_id"])
            break

    # 3. Remaining best terrain-matched stations up to max_stations
    for c in valid_local:
        if len(selected) >= max_stations:
            break
        if c["station_id"] not in seen_ids:
            item = dict(c)
            item["selection_role"] = "flanking_reference"
            selected.append(item)
            seen_ids.add(item["station_id"])

    # 4. Nearest manned synoptic reference stations (for 31-day archive C-B0024-001 continuity)
    synoptics = sorted(
        [c for c in candidates if c["station_id"] in synoptic_set and c["station_id"] not in seen_ids],
        key=lambda c: c["distance_km"],
    )
    for c in synoptics[:3]:
        item = dict(c)
        item["selection_role"] = "synoptic_archive_reference"
        selected.append(item)
        seen_ids.add(item["station_id"])

    return {
        "target_public": target.public_metadata(),
        "selection_criteria": {
            "max_local_distance_km": max_distance_km,
            "terrain_score_formula": "distance_km + abs(elevation_diff_m) / 100.0",
            "sentinel_filtering": "Stations with all core sensors returning -99/-998/-999 are excluded from primary selection",
        },
        "selected_stations": selected,
        "excluded_sensor_offline_nearby": [
            {
                "station_id": c["station_id"],
                "station_name": c["station_name"],
                "distance_km": c["distance_km"],
                "elevation_diff_m": c["elevation_diff_m"],
                "data_status": c["data_status"],
            }
            for c in sorted(offline_local, key=lambda x: x["distance_km"])[:5]
        ],
    }
