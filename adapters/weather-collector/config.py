"""Runtime configuration loader for DDS Weather Collector.

Security and privacy contract:
- Never log, serialize, or expose raw API keys or environment variable values.
- Never require private POI addresses, personal names, or itinerary details in public files.
- Exact POI coordinates may be supplied at runtime via env vars or a gitignored private JSON file.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CASE_ID = "DDS-ASTRO-BT-0001"
DEFAULT_REQUIRED_VARIABLES: Tuple[str, ...] = ("temperature_c", "relative_humidity_pct")
DEFAULT_EXPECTED_MODELS: Tuple[str, ...] = ("cwa_F-D0047-013", "ecmwf_ifs025", "gfs_seamless")
DEFAULT_EXPECTED_PAIRINGS = {
    "ecmwf_ifs025": {"case:DDS-ASTRO-BT-0001:elev_750m": ("C0E610",)},
    "gfs_seamless": {"case:DDS-ASTRO-BT-0001:elev_750m": ("C0E610",)},
    "cwa_F-D0047-013": {"township:10005080:大湖鄉": ("K2E710",)},
}


def expected_location_keys_for_target(target: "TargetLocation", location_map: Optional[Dict[str, Tuple[str, ...]]] = None) -> Tuple[str, ...]:
    """Return the configured forecast identities, never identities discovered from collected rows."""
    keys = set((location_map or {}).keys())
    keys.add(f"case:{target.case_id}:elev_{round(target.elevation_m)}m")
    if target.town == DEFAULT_TOWN:
        keys.add("township:10005080:大湖鄉")
    return tuple(sorted(keys))
DEFAULT_WINDOW_START = "2026-12-14T20:00:00+08:00"
DEFAULT_WINDOW_END = "2026-12-15T05:00:00+08:00"

# Documented, configurable WP-07 point-forecast pairing defaults (aligning with WP-02 elevation-band rules).
# Override via DDS_PAIRING_MAX_DISTANCE_KM, DDS_PAIRING_MAX_ELEVATION_DIFF_M,
# DDS_PAIRING_ALLOWED_ROLES, or DDS_PAIRING_LOCATION_STATION_MAP.
DEFAULT_PAIRING_MAX_DISTANCE_KM = 15.0
DEFAULT_PAIRING_MAX_ELEVATION_DIFF_M = 300.0
DEFAULT_PAIRING_ALLOWED_ROLES: Tuple[str, ...] = (
    "primary_elevation_match",
    "nearest_geographic_station",
    "flanking_reference",
)
DEFAULT_TEMPERATURE_LAPSE_RATE_C_PER_KM = 6.5

# Public-safe anonymized regional reference (Miaoli Dahu mid-elevation hillside; ~100m rounded).
# Exact private POI coordinates/elevation may be supplied via DDS_POI_CONFIG_PATH or env vars.
DEFAULT_REGION_LABEL = "Miaoli Dahu mid-elevation hillside (~730-754m)"
DEFAULT_COUNTY = "苗栗縣"
DEFAULT_TOWN = "大湖鄉"
DEFAULT_LAT = 24.381
DEFAULT_LON = 120.901
DEFAULT_ELEVATION_M = 750.0


@dataclass(frozen=True)
class TargetLocation:
    case_id: str
    region_label: str
    county: str
    town: str
    latitude: float
    longitude: float
    elevation_m: float
    coord_precision: str  # "private_exact" | "public_rounded_region"
    elevation_source: str

    def public_metadata(self) -> Dict[str, Any]:
        """Return safe metadata suitable for public logs/evidence without private addresses."""
        return {
            "case_id": self.case_id,
            "region_label": self.region_label,
            "county": self.county,
            "town": self.town,
            "latitude_rounded": round(self.latitude, 3),
            "longitude_rounded": round(self.longitude, 3),
            "elevation_m": round(self.elevation_m, 1),
            "coord_precision": self.coord_precision,
            "elevation_source": self.elevation_source,
        }


@dataclass(frozen=True)
class CollectorConfig:
    target: TargetLocation
    window_start: str
    window_end: str
    data_dir: Path
    db_path: Path
    satellite_dir: Path
    cwa_api_key_present: bool
    cwa_key_env_source: Optional[str]
    port: int
    refresh_interval_seconds: int
    cache_ttl_seconds: int
    user_agent: str
    pairing_max_distance_km: float = DEFAULT_PAIRING_MAX_DISTANCE_KM
    pairing_max_elevation_diff_m: float = DEFAULT_PAIRING_MAX_ELEVATION_DIFF_M
    pairing_allowed_station_roles: Tuple[str, ...] = DEFAULT_PAIRING_ALLOWED_ROLES
    pairing_location_station_map: Optional[Dict[str, Tuple[str, ...]]] = None
    temperature_lapse_rate_c_per_km: float = DEFAULT_TEMPERATURE_LAPSE_RATE_C_PER_KM

    def public_summary(self) -> Dict[str, Any]:
        return {
            "target": self.target.public_metadata(),
            "window_start": self.window_start,
            "window_end": self.window_end,
            "cwa_api_key_present": self.cwa_api_key_present,
            "cwa_key_env_source": self.cwa_key_env_source,
            "cwa_env_vars_checked": ["CWA_API_KEY", "CWA_AUTHORIZATION"],
            "db_configured": True,
            "refresh_interval_seconds": self.refresh_interval_seconds,
            "cache_ttl_seconds": self.cache_ttl_seconds,
            "backtest_pairing": {
                "max_distance_km": self.pairing_max_distance_km,
                "max_abs_elevation_diff_m": self.pairing_max_elevation_diff_m,
                "allowed_station_roles": list(self.pairing_allowed_station_roles),
                "location_station_map": {
                    k: list(v) for k, v in sorted((self.pairing_location_station_map or {}).items())
                },
            },
            "temperature_lapse_rate_c_per_km": self.temperature_lapse_rate_c_per_km,
        }


def get_cwa_api_key(env: Optional[Dict[str, str]] = None) -> tuple[Optional[str], Optional[str]]:
    """Return (secret_value, env_var_name) without ever logging the secret."""
    source = env if env is not None else os.environ
    for key_name in ("CWA_API_KEY", "CWA_AUTHORIZATION"):
        val = (source.get(key_name) or "").strip()
        if val:
            return val, key_name
    return None, None


def get_secret_values(env: Optional[Dict[str, str]] = None) -> List[str]:
    """Collect configured sensitive env values so reliability redaction can strip them."""
    source = env if env is not None else os.environ
    secrets: List[str] = []
    for k, v in source.items():
        if any(tok in k.upper() for tok in ("KEY", "TOKEN", "SECRET", "AUTH", "PASSWORD", "PAT")):
            cleaned = (v or "").strip()
            if len(cleaned) >= 8:
                secrets.append(cleaned)
    return secrets


def load_config(
    env: Optional[Dict[str, str]] = None,
    base_dir: Optional[Path] = None,
) -> CollectorConfig:
    source = env if env is not None else os.environ
    module_dir = base_dir or Path(__file__).resolve().parent

    # Optional private local POI config (gitignored; never committed to public repo)
    private_poi: Dict[str, Any] = {}
    poi_path_raw = (source.get("DDS_POI_CONFIG_PATH") or "").strip()
    if poi_path_raw:
        poi_path = Path(poi_path_raw)
        if poi_path.is_file():
            private_poi = json.loads(poi_path.read_text(encoding="utf-8"))

    has_exact = bool(private_poi) or (
        "DDS_POI_LAT" in source and "DDS_POI_LON" in source
    )

    lat = float(source.get("DDS_POI_LAT", private_poi.get("latitude", DEFAULT_LAT)))
    lon = float(source.get("DDS_POI_LON", private_poi.get("longitude", DEFAULT_LON)))
    elev = float(
        source.get(
            "DDS_POI_ELEVATION_M",
            private_poi.get("elevation_m", DEFAULT_ELEVATION_M),
        )
    )
    elev_source = str(
        source.get(
            "DDS_POI_ELEVATION_SOURCE",
            private_poi.get(
                "elevation_source",
                "Copernicus 90m DEM (729m) & local topographic reference (~750-754m)",
            ),
        )
    )

    target = TargetLocation(
        case_id=str(source.get("DDS_CASE_ID", private_poi.get("case_id", DEFAULT_CASE_ID))),
        region_label=str(
            source.get(
                "DDS_REGION_LABEL",
                private_poi.get("region_label", DEFAULT_REGION_LABEL),
            )
        ),
        county=str(source.get("DDS_COUNTY", private_poi.get("county", DEFAULT_COUNTY))),
        town=str(source.get("DDS_TOWN", private_poi.get("town", DEFAULT_TOWN))),
        latitude=lat,
        longitude=lon,
        elevation_m=elev,
        coord_precision="private_exact" if has_exact else "public_rounded_region",
        elevation_source=elev_source,
    )

    data_dir = Path(source.get("DDS_DATA_DIR", str(module_dir / "data"))).resolve()
    db_path = Path(source.get("DDS_DB_PATH", str(data_dir / "weather_collector.sqlite3"))).resolve()
    sat_dir = Path(source.get("DDS_SATELLITE_DIR", str(data_dir / "satellite"))).resolve()

    cwa_key, cwa_env = get_cwa_api_key(source)

    pairing_max_dist = float(
        source.get("DDS_PAIRING_MAX_DISTANCE_KM", str(DEFAULT_PAIRING_MAX_DISTANCE_KM))
    )
    pairing_max_elev = float(
        source.get("DDS_PAIRING_MAX_ELEVATION_DIFF_M", str(DEFAULT_PAIRING_MAX_ELEVATION_DIFF_M))
    )
    lapse_rate = float(source.get(
        "DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM",
        str(DEFAULT_TEMPERATURE_LAPSE_RATE_C_PER_KM),
    ))
    if lapse_rate <= 0:
        raise ValueError("DDS_TEMPERATURE_LAPSE_RATE_C_PER_KM must be positive")
    roles_raw = (source.get("DDS_PAIRING_ALLOWED_ROLES") or "").strip()
    if roles_raw:
        pairing_roles = tuple(r.strip() for r in roles_raw.split(",") if r.strip())
    else:
        pairing_roles = DEFAULT_PAIRING_ALLOWED_ROLES

    pairing_map: Optional[Dict[str, Tuple[str, ...]]] = None
    map_raw = (source.get("DDS_PAIRING_LOCATION_STATION_MAP") or "").strip()
    if map_raw:
        parsed_map = json.loads(map_raw)
        if not isinstance(parsed_map, dict):
            raise ValueError("DDS_PAIRING_LOCATION_STATION_MAP must be a JSON object mapping location_key -> station_ids")
        pairing_map = {
            str(k).strip(): tuple(str(s).strip() for s in (v or []) if str(s).strip())
            for k, v in parsed_map.items()
            if str(k).strip()
        }

    return CollectorConfig(
        target=target,
        window_start=str(source.get("DDS_WINDOW_START", DEFAULT_WINDOW_START)),
        window_end=str(source.get("DDS_WINDOW_END", DEFAULT_WINDOW_END)),
        data_dir=data_dir,
        db_path=db_path,
        satellite_dir=sat_dir,
        cwa_api_key_present=bool(cwa_key),
        cwa_key_env_source=cwa_env,
        port=int(source.get("PORT", "10000")),
        refresh_interval_seconds=int(source.get("DDS_REFRESH_INTERVAL_SECONDS", "1800")),
        cache_ttl_seconds=int(source.get("DDS_CACHE_TTL_SECONDS", "900")),
        user_agent="DDSWeatherCollector/0.2 (personal weather research)",
        pairing_max_distance_km=pairing_max_dist,
        pairing_max_elevation_diff_m=pairing_max_elev,
        pairing_allowed_station_roles=pairing_roles,
        pairing_location_station_map=pairing_map,
        temperature_lapse_rate_c_per_km=lapse_rate,
    )
