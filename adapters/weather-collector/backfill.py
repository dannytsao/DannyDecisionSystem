"""WP-03: Official historical observation backfill (CWA C-B0024-001/002 & CODiS status audit).

Hard rules:
- NEVER substitute forecasts or reanalysis for missing station observations.
- Explicitly mark publication delays (`MISSING_PUBLICATION_DELAY`) and missing values (`MISSING_SENSOR`).
- Never bypass CODiS WAF or access controls; record official rejection/unavailability honestly.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from cwa import CWAClient
from reliability import (
    fetch_with_retry,
    normalize_cwa_numeric,
    parse_iso_timestamp,
    utc_now_iso,
)

TZ_TST = timezone(timedelta(hours=8))


def generate_expected_hourly_slots(window_start_iso: str, window_end_iso: str) -> List[str]:
    """Generate inclusive hourly ISO timestamps in +08:00 for a target observation window."""
    start_dt = parse_iso_timestamp(window_start_iso)
    end_dt = parse_iso_timestamp(window_end_iso)
    if start_dt is None or end_dt is None or end_dt < start_dt:
        raise ValueError("Invalid window_start or window_end")
    cur = start_dt.astimezone(TZ_TST).replace(minute=0, second=0, microsecond=0)
    end_tst = end_dt.astimezone(TZ_TST).replace(minute=0, second=0, microsecond=0)
    slots: List[str] = []
    while cur <= end_tst:
        slots.append(cur.isoformat())
        cur += timedelta(hours=1)
    return slots


def parse_cb0024_archive(
    raw_json: Dict[str, Any],
    *,
    dataset_id: str,
    station_ids: List[str],
    window_start_iso: str,
    window_end_iso: str,
    acquired_at: str,
    payload_sha256: str,
    source_meta: Dict[str, Any],
    case_id: str,
) -> Dict[str, Any]:
    """Extract hourly archive observations for target stations & window from CWA C-B0024-001/002."""
    cwa_root = raw_json.get("cwaopendata") or {}
    issue_time = cwa_root.get("sent") or cwa_root.get("Sent")
    locations = (
        cwa_root.get("resources", {})
        .get("resource", {})
        .get("data", {})
        .get("surfaceObs", {})
        .get("location", [])
    )
    # Authenticated datastore responses use records/data rather than the S3
    # cwaopendata envelope.  Accept both shapes without relaxing station IDs.
    if not locations:
        records = raw_json.get("records") or (raw_json.get("data") or {}).get("records")
        if isinstance(records, dict):
            records = records.get("location") or records.get("locations") or records.get("records")
        if isinstance(records, list):
            locations = records
    if not locations:
        data = raw_json.get("data") or {}
        locations = data.get("surfaceObs", {}).get("location", []) if isinstance(data, dict) else []
    if isinstance(locations, dict):
        locations = [locations]
    # Some REST/datastore captures flatten one station observation per record.
    # Normalize those records into the archive location/time shape below.
    if locations and all(isinstance(x, dict) and (x.get("StationID") or x.get("StationId")) for x in locations):
        grouped: Dict[str, Dict[str, Any]] = {}
        for record in locations:
            sid = str(record.get("StationID") or record.get("StationId"))
            loc = grouped.setdefault(sid, {"station": {"StationID": sid, "StationName": record.get("StationName", ""), "StationAltitude": record.get("StationAltitude") or record.get("Altitude")}, "stationObsTimes": {"stationObsTime": []}})
            elements = record.get("weatherElements") or record.get("WeatherElement") or record.get("weatherElement") or {}
            if isinstance(elements, list):
                elements = {str(e.get("ElementName") or e.get("elementName")): e.get("ElementValue") or e.get("value") for e in elements if isinstance(e, dict)}
            loc["stationObsTimes"]["stationObsTime"].append({"DateTime": record.get("DateTime") or record.get("ObsTime") or record.get("obsTime"), "weatherElements": elements})
        locations = list(grouped.values())

    wanted = set(station_ids)
    expected_slots = generate_expected_hourly_slots(window_start_iso, window_end_iso)
    expected_set = set(expected_slots)
    start_utc = parse_iso_timestamp(window_start_iso)
    end_utc = parse_iso_timestamp(window_end_iso)

    station_coverage: Dict[str, Dict[str, Any]] = {}
    records: List[Dict[str, Any]] = []
    archive_max_ts: Optional[str] = None
    archive_min_ts: Optional[str] = None

    for loc in locations:
        st = loc.get("station") or {}
        sid = str(st.get("StationID") or st.get("StationId") or "").strip()
        if not sid:
            continue
        obs_times = (loc.get("stationObsTimes") or {}).get("stationObsTime") or []
        if isinstance(obs_times, dict):
            obs_times = [obs_times]

        if obs_times:
            first_t = obs_times[0].get("DateTime")
            last_t = obs_times[-1].get("DateTime")
            if first_t and (archive_min_ts is None or first_t < archive_min_ts):
                archive_min_ts = first_t
            if last_t and (archive_max_ts is None or last_t > archive_max_ts):
                archive_max_ts = last_t

        if sid not in wanted:
            continue

        found_slots: Dict[str, Dict[str, Any]] = {}
        for row in obs_times:
            dt_str = row.get("DateTime")
            dt_utc = parse_iso_timestamp(dt_str)
            if dt_utc is None or start_utc is None or end_utc is None:
                continue
            if not (start_utc <= dt_utc <= end_utc):
                continue
            slot_tst = dt_utc.astimezone(TZ_TST).isoformat()
            we = row.get("weatherElements") or {}
            variables = {
                "temperature_c": normalize_cwa_numeric(we.get("AirTemperature")),
                "relative_humidity_pct": normalize_cwa_numeric(we.get("RelativeHumidity")),
                "wind_speed_ms": normalize_cwa_numeric(we.get("WindSpeed")),
                "wind_direction_deg": normalize_cwa_numeric(we.get("WindDirection")),
                "air_pressure_hpa": normalize_cwa_numeric(we.get("AirPressure")),
                "precipitation_mm": normalize_cwa_numeric(we.get("Precipitation")),
                "sunshine_duration_hr": normalize_cwa_numeric(we.get("SunshineDuration")),
                "weather_text": None,
                "visibility_desc": None,
            }
            has_core = any(
                variables[k] is not None
                for k in ("temperature_c", "relative_humidity_pct", "wind_speed_ms", "air_pressure_hpa")
            )
            found_slots[slot_tst] = {
                "case_id": case_id,
                "source": f"cwa_archive_{dataset_id}",
                "dataset_id": dataset_id,
                "station_id": sid,
                "station_name": str(st.get("StationName") or ""),
                "county": None,
                "town": None,
                "station_lat": None,
                "station_lon": None,
                "station_alt_m": normalize_cwa_numeric(st.get("StationAltitude") or st.get("Altitude")),
                "obs_time": slot_tst,
                "issue_time": issue_time,
                "acquired_at": acquired_at,
                "data_status": "OBSERVED" if has_core else "MISSING_SENSOR",
                "variables": variables,
                "payload_sha256": payload_sha256,
                "provenance": {
                    "archive_dataset_id": dataset_id,
                    "archive_sent": issue_time,
                    "url": source_meta.get("url"),
                    "http_status": source_meta.get("http_status"),
                    "last_modified": source_meta.get("last_modified"),
                    "substituted_with_forecast": False,
                },
            }

        # Emit explicit missing/publication-delay markers for every expected hour not present
        missing_slots: List[str] = []
        max_dt_utc = parse_iso_timestamp(obs_times[-1].get("DateTime")) if obs_times else None
        for slot in expected_slots:
            if slot in found_slots:
                records.append(found_slots[slot])
            else:
                slot_utc = parse_iso_timestamp(slot)
                is_pub_delay = max_dt_utc is not None and slot_utc is not None and slot_utc > max_dt_utc
                status = "MISSING_PUBLICATION_DELAY" if is_pub_delay else "MISSING_UNAVAILABLE"
                missing_slots.append(slot)
                records.append(
                    {
                        "case_id": case_id,
                        "source": f"cwa_archive_{dataset_id}",
                        "dataset_id": dataset_id,
                        "station_id": sid,
                        "station_name": str(st.get("StationName") or ""),
                        "county": None,
                        "town": None,
                        "station_lat": None,
                        "station_lon": None,
                        "station_alt_m": normalize_cwa_numeric(st.get("StationAltitude") or st.get("Altitude")),
                        "obs_time": slot,
                        "issue_time": issue_time,
                        "acquired_at": acquired_at,
                        "data_status": status,
                        "variables": {},
                        "payload_sha256": payload_sha256,
                        "provenance": {
                            "archive_dataset_id": dataset_id,
                            "archive_sent": issue_time,
                            "archive_latest_obs_time": obs_times[-1].get("DateTime") if obs_times else None,
                            "missing_reason": status,
                            "substituted_with_forecast": False,
                        },
                    }
                )

        station_coverage[sid] = {
            "station_name": str(st.get("StationName") or ""),
            "archive_first_obs": obs_times[0].get("DateTime") if obs_times else None,
            "archive_last_obs": obs_times[-1].get("DateTime") if obs_times else None,
            "expected_hours": len(expected_slots),
            "observed_hours": sum(1 for r in found_slots.values() if r["data_status"] == "OBSERVED"),
            "missing_hours": len(missing_slots),
            "publication_delay_detected": bool(
                max_dt_utc is not None and end_utc is not None and end_utc > max_dt_utc
            ),
        }

    stations_not_in_dataset = sorted(wanted - set(station_coverage.keys()))
    total_expected = len(expected_slots) * max(1, len(station_coverage))
    total_observed = sum(v["observed_hours"] for v in station_coverage.values())

    if station_coverage and total_observed == total_expected:
        status = "PASS"
    elif total_observed > 0:
        status = "PARTIAL"
    else:
        status = "PARTIAL_PUBLICATION_DELAY" if (
            archive_max_ts and parse_iso_timestamp(window_end_iso) and parse_iso_timestamp(archive_max_ts)
            and parse_iso_timestamp(window_end_iso) > parse_iso_timestamp(archive_max_ts)
        ) else "MISSING"

    return {
        "dataset_id": dataset_id,
        "case_id": case_id,
        "window_start": window_start_iso,
        "window_end": window_end_iso,
        "expected_slots": expected_slots,
        "archive_sent": issue_time,
        "archive_last_modified": source_meta.get("last_modified"),
        "archive_min_obs_time": archive_min_ts,
        "archive_max_obs_time": archive_max_ts,
        "status": status,
        "observed_records": total_observed,
        "expected_records_for_matched_stations": len(expected_slots) * len(station_coverage),
        "station_coverage": station_coverage,
        "stations_not_in_dataset": stations_not_in_dataset,
        "substituted_with_forecast": False,
        "records": records,
    }


def probe_codis_availability(
    *,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Non-intrusively check official CWA CODiS endpoint status without bypassing WAF."""
    url = "https://codis.cwa.gov.tw/api/station_data"
    checked_at = utc_now_iso()
    try:
        raw, meta = fetch_with_retry(
            url,
            timeout=15,
            max_retries=0,
            urlopen_fn=urlopen_fn,
        )
        body = raw.decode("utf-8", "replace")
        if "Request Rejected" in body or "support ID" in body:
            return {
                "checked_at": checked_at,
                "url": url,
                "status": "BLOCKED_BY_WAF",
                "http_status": meta["http_status"],
                "note": "CODiS automated HTTP request rejected by upstream WAF; per policy, access controls are not bypassed.",
            }
        return {
            "checked_at": checked_at,
            "url": url,
            "status": "REACHABLE",
            "http_status": meta["http_status"],
            "content_type": meta.get("content_type"),
        }
    except Exception as exc:
        return {
            "checked_at": checked_at,
            "url": url,
            "status": "UNREACHABLE",
            "error": str(exc),
        }


def run_backfill(
    client: CWAClient,
    *,
    case_id: str,
    window_start_iso: str,
    window_end_iso: str,
    manned_station_ids: List[str],
    auto_station_ids: Optional[List[str]] = None,
    include_auto_archive: bool = False,
) -> Dict[str, Any]:
    """Execute WP-03 backfill against official CWA rolling 31-day archives.

    Note: C-B0024-002.json (automatic stations) is ~104 MB; `include_auto_archive=True`
    downloads and parses it, whereas `False` checks its metadata via HEAD/skip unless requested.
    """
    manned_res: Optional[Dict[str, Any]] = None
    if manned_station_ids:
        raw_manned, meta_manned = client.fetch_dataset_json(
            "C-B0024-001", timeout=45, max_bytes=30_000_000, require_api_key=True
        )
        manned_res = parse_cb0024_archive(
            raw_manned,
            dataset_id="C-B0024-001",
            station_ids=manned_station_ids,
            window_start_iso=window_start_iso,
            window_end_iso=window_end_iso,
            acquired_at=meta_manned["acquired_at"],
            payload_sha256=meta_manned["sha256"],
            source_meta=meta_manned,
            case_id=case_id,
        )

    auto_res: Optional[Dict[str, Any]] = None
    if include_auto_archive and auto_station_ids:
        raw_auto, meta_auto = client.fetch_dataset_json(
            "C-B0024-002", timeout=90, max_bytes=160_000_000, require_api_key=True
        )
        auto_res = parse_cb0024_archive(
            raw_auto,
            dataset_id="C-B0024-002",
            station_ids=auto_station_ids,
            window_start_iso=window_start_iso,
            window_end_iso=window_end_iso,
            acquired_at=meta_auto["acquired_at"],
            payload_sha256=meta_auto["sha256"],
            source_meta=meta_auto,
            case_id=case_id,
        )

    codis_probe = probe_codis_availability(urlopen_fn=client._urlopen_fn)
    return {
        "case_id": case_id,
        "executed_at": utc_now_iso(),
        "window_start": window_start_iso,
        "window_end": window_end_iso,
        "manned_archive": manned_res,
        "auto_archive": auto_res,
        "codis_probe": codis_probe,
        "substituted_with_forecast": False,
    }
