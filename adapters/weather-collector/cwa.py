"""WP-01: CWA OpenData client supporting both authenticated REST API and official CWA public S3 mirror.

Credential policy:
- Checks CWA_API_KEY / CWA_AUTHORIZATION from environment without ever logging or returning key values.
- If a CWA API key is present, attempts opendata.cwa.gov.tw REST API first (primary).
- If unconfigured or REST fails, falls back to CWA's official public S3 OpenData bucket
  (cwaopendata.s3.ap-northeast-1.amazonaws.com), explicitly recording auth_mode and provenance.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from config import get_cwa_api_key, get_secret_values
from reliability import (
    CooldownTracker,
    check_freshness,
    fetch_with_retry,
    normalize_cwa_numeric,
    normalize_cwa_text,
    redact_secrets,
    utc_now_iso,
)


CWA_REST_BASE = "https://opendata.cwa.gov.tw/api/v1/rest/datastore"
CWA_S3_BASE = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com"

S3_DATASET_PATHS: Dict[str, str] = {
    "O-A0001-001": "Observation/O-A0001-001.json",
    "O-A0002-001": "Observation/O-A0002-001.json",
    "O-A0003-001": "Observation/O-A0003-001.json",
    "F-D0047-013": "Forecast/F-D0047-013.json",
    "F-D0047-015": "Forecast/F-D0047-015.json",
    "F-D0047-005": "Forecast/F-D0047-005.json",
    "C-B0024-001": "Climate/C-B0024-001.json",
    "C-B0024-002": "Climate/C-B0024-002.json",
}

# County -> official township forecast datasets.  The short (3-day) and week
# datasets are kept explicit because CWA publishes them as separate resources.
# This is a local routing table only; availability is still checked when a
# client fetches the dataset.
CWA_TOWNSHIP_DATASETS: Dict[str, Dict[str, str]] = {
    "苗栗縣": {"short": "F-D0047-013", "week": "F-D0047-015"},
    "桃園市": {"short": "F-D0047-005", "week": "F-D0047-007"},
}
S3_DATASET_PATHS.update({
    "F-D0047-007": "Forecast/F-D0047-007.json",
})


def township_dataset_ids(county: str) -> Dict[str, str]:
    """Return the configured CWA datasets for *county* without network access."""
    try:
        return dict(CWA_TOWNSHIP_DATASETS[county])
    except KeyError as exc:
        raise ValueError(f"unsupported CWA township county: {county}") from exc


def _extract_wgs84(geo: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    coords = geo.get("Coordinates") or geo.get("coordinates") or []
    if isinstance(coords, dict):
        coords = [coords]
    for item in coords:
        if str(item.get("CoordinateName", "")).upper() == "WGS84":
            lat = normalize_cwa_numeric(item.get("StationLatitude"))
            lon = normalize_cwa_numeric(item.get("StationLongitude"))
            return lat, lon
    return None, None


def parse_station_observations(
    raw_json: Dict[str, Any],
    *,
    dataset_id: str,
    acquired_at: str,
    payload_sha256: str,
    source_meta: Dict[str, Any],
    case_id: str,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Parse both CWA REST (`records.Station`) and CWA S3 (`cwaopendata.dataset.Station`) formats."""
    issue_time: Optional[str] = None
    stations_raw: List[Dict[str, Any]] = []

    if "cwaopendata" in raw_json:
        cwa_root = raw_json["cwaopendata"]
        issue_time = cwa_root.get("sent") or cwa_root.get("Sent")
        ds = cwa_root.get("dataset") or cwa_root.get("Dataset") or {}
        st = ds.get("Station") or []
        stations_raw = st if isinstance(st, list) else [st]
    elif "records" in raw_json:
        recs = raw_json["records"]
        issue_time = recs.get("issue_time") or recs.get("issueTime") or recs.get("sent") or recs.get("Sent")
        st = recs.get("Station") or recs.get("location") or []
        stations_raw = st if isinstance(st, list) else [st]

    normalized: List[Dict[str, Any]] = []
    for st in stations_raw:
        if not isinstance(st, dict):
            continue
        station_id = str(st.get("StationId") or st.get("stationId") or "").strip()
        station_name = str(st.get("StationName") or st.get("locationName") or "").strip()
        obs_time = None
        if isinstance(st.get("ObsTime"), dict):
            obs_time = st["ObsTime"].get("DateTime") or st["ObsTime"].get("obsTime")
        elif isinstance(st.get("time"), dict):
            obs_time = st["time"].get("obsTime")
        if not station_id or not obs_time:
            continue

        geo = st.get("GeoInfo") or {}
        lat, lon = _extract_wgs84(geo)
        alt_m = normalize_cwa_numeric(geo.get("StationAltitude"))
        wx = st.get("WeatherElement") or {}
        now_blk = wx.get("Now") if isinstance(wx.get("Now"), dict) else {}
        gust_blk = wx.get("GustInfo") if isinstance(wx.get("GustInfo"), dict) else {}

        temp_c = normalize_cwa_numeric(wx.get("AirTemperature"))
        rh_pct = normalize_cwa_numeric(wx.get("RelativeHumidity"))
        wind_ms = normalize_cwa_numeric(wx.get("WindSpeed"))
        wind_dir = normalize_cwa_numeric(wx.get("WindDirection"))
        pressure_hpa = normalize_cwa_numeric(wx.get("AirPressure"))
        precip_mm = normalize_cwa_numeric(now_blk.get("Precipitation"))
        gust_ms = normalize_cwa_numeric(gust_blk.get("PeakGustSpeed"))
        weather_text = normalize_cwa_text(wx.get("Weather"))
        visibility_desc = normalize_cwa_text(wx.get("VisibilityDescription"))
        sunshine_hr = normalize_cwa_numeric(wx.get("SunshineDuration"))

        variables = {
            "temperature_c": temp_c,
            "relative_humidity_pct": rh_pct,
            "wind_speed_ms": wind_ms,
            "wind_direction_deg": wind_dir,
            "gust_speed_ms": gust_ms,
            "air_pressure_hpa": pressure_hpa,
            "precipitation_mm": precip_mm,
            "weather_text": weather_text,
            "visibility_desc": visibility_desc,
            "sunshine_duration_hr": sunshine_hr,
        }
        has_core_measurement = any(
            variables[k] is not None for k in ("temperature_c", "relative_humidity_pct", "wind_speed_ms", "air_pressure_hpa")
        )
        data_status = "OBSERVED" if has_core_measurement else "MISSING_SENSOR"

        normalized.append(
            {
                "case_id": case_id,
                "source": source_meta.get("source_label", "cwa"),
                "dataset_id": dataset_id,
                "station_id": station_id,
                "station_name": station_name,
                "county": geo.get("CountyName"),
                "town": geo.get("TownName"),
                "geocode": geo.get("TownCode") or geo.get("towncode"),
                "station_lat": lat,
                "station_lon": lon,
                "station_alt_m": alt_m,
                "obs_time": obs_time,
                "issue_time": issue_time,
                "acquired_at": acquired_at,
                "data_status": data_status,
                "variables": variables,
                "payload_sha256": payload_sha256,
                "provenance": {
                    "auth_mode": source_meta.get("auth_mode"),
                    "url": source_meta.get("url"),
                    "http_status": source_meta.get("http_status"),
                    "last_modified": source_meta.get("last_modified"),
                    "dataset_sent": issue_time,
                    "fallback_used": source_meta.get("fallback_used", False),
                },
            }
        )
    return issue_time, normalized


def parse_township_forecast(
    raw_json: Dict[str, Any],
    *,
    dataset_id: str,
    town_name: str,
    acquired_at: str,
    payload_sha256: str,
    source_meta: Dict[str, Any],
    case_id: str,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """Parse CWA F-D0047-013/015 township forecast JSON into hourly/interval forecast rows."""
    cwa_root = raw_json.get("cwaopendata") or {}
    issue_time = cwa_root.get("Sent") or cwa_root.get("sent")
    ds = cwa_root.get("Dataset") or cwa_root.get("dataset") or {}
    locs_wrap = ds.get("Locations") or ds.get("locations") or {}
    locs = locs_wrap.get("Location") or locs_wrap.get("location") or []
    if isinstance(locs, dict):
        locs = [locs]

    target_loc = None
    for loc in locs:
        if (loc.get("LocationName") or loc.get("locationName")) == town_name:
            target_loc = loc
            break
    if target_loc is None:
        return issue_time, []

    by_time: Dict[str, Dict[str, Any]] = {}
    by_interval: Dict[Tuple[str, str], Dict[str, Any]] = {}
    interval_weather: List[Tuple[str, str, Dict[str, Any]]] = []

    for elem in target_loc.get("WeatherElement") or []:
        ename = elem.get("ElementName") or ""
        times = elem.get("Time") or []
        if isinstance(times, dict):
            times = [times]
        for entry in times:
            ev = entry.get("ElementValue") or {}
            if isinstance(ev, list) and ev:
                ev = ev[0]
            dt = entry.get("DataTime")
            if dt:
                slot = by_time.setdefault(dt, {})
                if ename == "溫度":
                    slot["temperature_c"] = normalize_cwa_numeric(ev.get("Temperature"))
                elif ename == "露點溫度":
                    slot["dew_point_c"] = normalize_cwa_numeric(ev.get("DewPoint"))
                elif ename == "相對濕度":
                    slot["relative_humidity_pct"] = normalize_cwa_numeric(ev.get("RelativeHumidity"))
                elif ename == "風速":
                    slot["wind_speed_ms"] = normalize_cwa_numeric(ev.get("WindSpeed"))
                elif ename == "風向":
                    slot["wind_direction_text"] = normalize_cwa_text(ev.get("WindDirection"))
            elif entry.get("StartTime") and entry.get("EndTime"):
                start = entry["StartTime"]
                end = entry["EndTime"]
                interval_weather.append((start, end, {"name": ename, "ev": ev}))
                interval = by_interval.setdefault((start, end), {})
                if ename in ("溫度", "平均溫度"):
                    interval["temperature_c"] = normalize_cwa_numeric(ev.get("Temperature"))
                elif ename in ("露點溫度", "平均露點溫度"):
                    interval["dew_point_c"] = normalize_cwa_numeric(ev.get("DewPoint"))
                elif ename in ("相對濕度", "平均相對濕度"):
                    interval["relative_humidity_pct"] = normalize_cwa_numeric(ev.get("RelativeHumidity"))
                elif ename in ("風速",):
                    interval["wind_speed_ms"] = normalize_cwa_numeric(ev.get("WindSpeed"))
                elif ename in ("風向",):
                    interval["wind_direction_text"] = normalize_cwa_text(ev.get("WindDirection"))
                elif ename == "天氣現象":
                    interval["weather_text"] = normalize_cwa_text(ev.get("Weather"))
                    interval["weather_code"] = normalize_cwa_text(ev.get("WeatherCode"))
                elif "降雨機率" in ename:
                    interval["pop_pct"] = normalize_cwa_numeric(ev.get("ProbabilityOfPrecipitation"))

    # Attach 3-hour interval weather/PoP onto matching point timestamps
    for ts, slot in by_time.items():
        for st, et, payload in interval_weather:
            if st <= ts < et:
                ename = payload["name"]
                ev = payload["ev"]
                if ename == "天氣現象":
                    slot["weather_text"] = normalize_cwa_text(ev.get("Weather"))
                    slot["weather_code"] = normalize_cwa_text(ev.get("WeatherCode"))
                elif "降雨機率" in ename:
                    slot["pop_pct"] = normalize_cwa_numeric(ev.get("ProbabilityOfPrecipitation"))

    records: List[Dict[str, Any]] = []
    geocode = str(target_loc.get("Geocode") or town_name)
    for valid_time in sorted(by_time.keys()):
        records.append(
            {
                "case_id": case_id,
                "source": source_meta.get("source_label", "cwa_township_forecast"),
                "model": f"cwa_{dataset_id}",
                "location_key": f"township:{geocode}:{town_name}",
                "issue_time": issue_time,
                "run_time": issue_time,
                "valid_time": valid_time,
                "acquired_at": acquired_at,
                "variables": by_time[valid_time],
                "payload_sha256": payload_sha256,
                "provenance": {
                    "auth_mode": source_meta.get("auth_mode"),
                    "dataset_id": dataset_id,
                    "town_name": town_name,
                    "geocode": geocode,
                    "url": source_meta.get("url"),
                    "http_status": source_meta.get("http_status"),
                    "last_modified": source_meta.get("last_modified"),
                    "fallback_used": source_meta.get("fallback_used", False),
                },
            }
        )
    # 12-hour datasets (for example F-D0047-007) have no DataTime points.
    # Emit one row per interval while retaining the interval end for window
    # overlap checks.  Point-based datasets keep their historical rows above.
    if not by_time:
        for (valid_time, end_time), variables in sorted(by_interval.items()):
            records.append(
                {
                    "case_id": case_id,
                    "source": source_meta.get("source_label", "cwa_township_forecast"),
                    "model": f"cwa_{dataset_id}",
                    "location_key": f"township:{geocode}:{town_name}",
                    "issue_time": issue_time,
                    "run_time": issue_time,
                    "valid_time": valid_time,
                    "end_time": end_time,
                    "acquired_at": acquired_at,
                    "variables": variables,
                    "payload_sha256": payload_sha256,
                    "provenance": {
                        "auth_mode": source_meta.get("auth_mode"),
                        "dataset_id": dataset_id,
                        "town_name": town_name,
                        "geocode": geocode,
                        "url": source_meta.get("url"),
                        "http_status": source_meta.get("http_status"),
                        "last_modified": source_meta.get("last_modified"),
                        "fallback_used": source_meta.get("fallback_used", False),
                    },
                }
            )
    return issue_time, records


class CWAClient:
    """Fetches official CWA datasets with REST-primary / S3-fallback and strict key redaction."""

    def __init__(
        self,
        *,
        env: Optional[Dict[str, str]] = None,
        cooldown: Optional[CooldownTracker] = None,
        urlopen_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._env = env
        self._api_key, self._key_env_name = get_cwa_api_key(env)
        self._secrets = tuple(get_secret_values(env))
        self._cooldown = cooldown or CooldownTracker()
        self._urlopen_fn = urlopen_fn

    @property
    def api_key_present(self) -> bool:
        return bool(self._api_key)

    def probe_rest_credential(self, dataset_id: str = "O-A0001-001") -> Dict[str, Any]:
        """Verify CWA REST API key presence and validity without ever exposing the key."""
        checked_at = utc_now_iso()
        if not self._api_key:
            return {
                "checked_at": checked_at,
                "dataset_id": dataset_id,
                "cwa_api_key_present": False,
                "env_var_source": None,
                "rest_status": "MISSING_CREDENTIAL",
                "http_status": None,
                "note": "No CWA_API_KEY or CWA_AUTHORIZATION configured; opendata.cwa.gov.tw REST API requires owner credential.",
            }
        url = f"{CWA_REST_BASE}/{dataset_id}?" + urlencode({"Authorization": self._api_key, "limit": 1})
        try:
            raw, meta = fetch_with_retry(
                url,
                timeout=15,
                max_retries=1,
                cooldown=self._cooldown,
                source_key=f"cwa_rest:{dataset_id}",
                extra_secrets=self._secrets,
                urlopen_fn=self._urlopen_fn,
            )
            parsed = json.loads(raw.decode("utf-8"))
            ok = str(parsed.get("success", "")).lower() == "true"
            return {
                "checked_at": checked_at,
                "dataset_id": dataset_id,
                "cwa_api_key_present": True,
                "env_var_source": self._key_env_name,
                "rest_status": "VALID" if ok else "UNEXPECTED_RESPONSE",
                "http_status": meta["http_status"],
                "sha256": meta["sha256"],
                "url_redacted": meta["url"],
            }
        except Exception as exc:
            return {
                "checked_at": checked_at,
                "dataset_id": dataset_id,
                "cwa_api_key_present": True,
                "env_var_source": self._key_env_name,
                "rest_status": "INVALID_OR_UNREACHABLE",
                "error_redacted": redact_secrets(str(exc), self._secrets),
            }

    def fetch_dataset_json(
        self,
        dataset_id: str,
        *,
        allow_s3_fallback: bool = True,
        timeout: int = 30,
        max_bytes: int = 120_000_000,
        require_api_key: bool = False,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Fetch official CWA JSON via REST (if key set) or official CWA public S3 OpenData mirror."""
        if require_api_key and not self._api_key:
            raise RuntimeError(
                "CWA credential required for station observations; set CWA_API_KEY or CWA_AUTHORIZATION"
            )
        # A station archive is an authenticated evidence source.  Never downgrade
        # an explicitly required request to the public mirror after REST rejects it.
        allow_s3_fallback = bool(allow_s3_fallback and not require_api_key)
        rest_error: Optional[str] = None
        if self._api_key:
            rest_url = f"{CWA_REST_BASE}/{dataset_id}?" + urlencode({"Authorization": self._api_key})
            try:
                raw, meta = fetch_with_retry(
                    rest_url,
                    timeout=timeout,
                    max_retries=2,
                    max_bytes=max_bytes,
                    cooldown=self._cooldown,
                    source_key=f"cwa_rest:{dataset_id}",
                    extra_secrets=self._secrets,
                    urlopen_fn=self._urlopen_fn,
                )
                meta["auth_mode"] = f"cwa_rest_api_key:{self._key_env_name}"
                meta["source_label"] = "cwa_rest"
                meta["fallback_used"] = False
                return json.loads(raw.decode("utf-8")), meta
            except Exception as exc:
                rest_error = redact_secrets(str(exc), self._secrets)
                if not allow_s3_fallback:
                    raise

        s3_path = S3_DATASET_PATHS.get(dataset_id)
        if not s3_path:
            raise ValueError(f"Unsupported CWA dataset_id for S3 fallback: {dataset_id}")
        s3_url = f"{CWA_S3_BASE}/{s3_path}"
        raw, meta = fetch_with_retry(
            s3_url,
            timeout=timeout,
            max_retries=2,
            max_bytes=max_bytes,
            cooldown=self._cooldown,
            source_key=f"cwa_s3:{dataset_id}",
            extra_secrets=self._secrets,
            urlopen_fn=self._urlopen_fn,
        )
        meta["auth_mode"] = "cwa_official_s3_public_opendata"
        meta["source_label"] = "cwa_s3_opendata"
        meta["fallback_used"] = True
        if rest_error:
            meta["primary_rest_error_redacted"] = rest_error
        return json.loads(raw.decode("utf-8")), meta

    def fetch_station_observations(
        self,
        *,
        dataset_id: str = "O-A0001-001",
        case_id: str = "DDS-ASTRO-BT-0001",
        max_age_seconds: int = 5400,
    ) -> Dict[str, Any]:
        """Fetch and normalize current CWA station observations with freshness metadata."""
        raw_json, meta = self.fetch_dataset_json(dataset_id, require_api_key=True)
        issue_time, records = parse_station_observations(
            raw_json,
            dataset_id=dataset_id,
            acquired_at=meta["acquired_at"],
            payload_sha256=meta["sha256"],
            source_meta=meta,
            case_id=case_id,
        )
        freshness = check_freshness(issue_time, max_age_seconds=max_age_seconds)
        return {
            "dataset_id": dataset_id,
            "issue_time": issue_time,
            "acquired_at": meta["acquired_at"],
            "station_count": len(records),
            "freshness": freshness,
            "meta": meta,
            "observations": records,
        }

    def fetch_township_forecast(
        self,
        *,
        dataset_id: str = "F-D0047-013",
        town_name: str = "大湖鄉",
        case_id: str = "DDS-ASTRO-BT-0001",
        max_age_seconds: int = 21600,
    ) -> Dict[str, Any]:
        """Fetch and normalize official CWA township forecast for target township."""
        raw_json, meta = self.fetch_dataset_json(dataset_id)
        issue_time, records = parse_township_forecast(
            raw_json,
            dataset_id=dataset_id,
            town_name=town_name,
            acquired_at=meta["acquired_at"],
            payload_sha256=meta["sha256"],
            source_meta=meta,
            case_id=case_id,
        )
        freshness = check_freshness(issue_time, max_age_seconds=max_age_seconds)
        return {
            "dataset_id": dataset_id,
            "town_name": town_name,
            "issue_time": issue_time,
            "acquired_at": meta["acquired_at"],
            "record_count": len(records),
            "freshness": freshness,
            "meta": meta,
            "forecasts": records,
        }

    def fetch_township_locations(
        self, *, dataset_id: str, max_age_seconds: int = 21600
    ) -> Dict[str, Any]:
        """Fetch the township index used during case creation.

        The index is deliberately returned separately from forecast rows so a
        caller can validate a place before selecting a station or writing a
        case spec.  Tests can inject ``urlopen_fn`` and remain fully offline.
        """
        raw_json, meta = self.fetch_dataset_json(dataset_id)
        root = raw_json.get("cwaopendata") or {}
        ds = root.get("Dataset") or root.get("dataset") or {}
        wrapper = ds.get("Locations") or ds.get("locations") or {}
        locations = wrapper.get("Location") or wrapper.get("location") or []
        if isinstance(locations, dict):
            locations = [locations]
        rows = [
            {"LocationName": x.get("LocationName") or x.get("locationName"),
             "Geocode": x.get("Geocode") or x.get("geocode")}
            for x in locations if isinstance(x, dict) and (x.get("LocationName") or x.get("locationName"))
        ]
        sent = root.get("Sent") or root.get("sent")
        return {
            "dataset_id": dataset_id,
            "issue_time": sent,
            "acquired_at": meta["acquired_at"],
            "freshness": check_freshness(sent, max_age_seconds=max_age_seconds),
            "meta": meta,
            "locations": rows,
        }
