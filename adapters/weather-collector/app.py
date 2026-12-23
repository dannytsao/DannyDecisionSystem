"""DDS Weather Collector service (WP-01 through WP-08).

Preserves compatibility with the PR #9 pilot endpoints (`/health`, `/forecast`, `/image/cwa`)
while adding:
- CWA station observations (O-A0001-001 / O-A0003-001) & township forecast (F-D0047-013)
- Representative station selection with horizontal distance & elevation delta
- Append-only SQLite persistence across restarts with content-hash deduplication
- Official CWA satellite imagery + companion JSON ObsTime preservation & quality checks
- Reproducible backtest endpoint (`/backtest`) and HOLD-DATA guarded decision endpoint (`/decision`)
- Reliability metrics endpoint (`/metrics/reliability`) with redacted failure logging
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

from backfill import generate_expected_hourly_slots
from backtest import PointPairingPolicy, run_backtest_report
from config import CollectorConfig, DEFAULT_EXPECTED_MODELS, DEFAULT_EXPECTED_PAIRINGS, DEFAULT_REQUIRED_VARIABLES, expected_location_keys_for_target, get_secret_values, load_config
from cwa import CWAClient, township_dataset_ids
from decision import guarded_decision
from reliability import (
    CooldownTracker,
    check_freshness,
    fetch_with_retry,
    redact_secrets,
    utc_now_iso,
    validate_forecast_schema,
    validate_observation_schema,
)
from satellite import acquire_cwa_satellite
from stations import select_representative_stations
from storage import AppendOnlyStore
from snapshots import FileSnapshotStore
from cases import LEADS
from scheduler import tick as scheduler_tick
from capture import capture_snapshot
from review import build_review
from scoring import score_pairs
from compare import compare_case

TZ_TST = timezone(timedelta(hours=8))
OPEN_METEO_BASE = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_FIELDS = [
    "temperature_2m",
    "dew_point_2m",
    "relative_humidity_2m",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
    "precipitation",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
]


def _cwa_forecast_rows(
    result: Dict[str, Any],
    *,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> List[Dict[str, Any]]:
    rows = list(result.get("forecasts") or [])
    if window_start is None or window_end is None:
        return rows[:12]
    start = datetime.fromisoformat(window_start)
    end = datetime.fromisoformat(window_end)
    selected = []
    for row in rows:
        try:
            valid_time = datetime.fromisoformat(str(row.get("valid_time")))
            if valid_time.tzinfo is None or start.tzinfo is None or end.tzinfo is None:
                continue
            end_time_raw = row.get("end_time")
            if end_time_raw:
                end_time = datetime.fromisoformat(str(end_time_raw))
                if end_time.tzinfo is None:
                    continue
                overlaps = valid_time < end and end_time > start
            else:
                overlaps = start <= valid_time <= end
            if overlaps:
                selected.append(row)
        except (TypeError, ValueError):
            continue
    return selected


def _cwa_weather_texts(
    result: Dict[str, Any],
    *,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> List[str]:
    """Extract township weather text from rows inside the target window."""
    return sorted({
        (row.get("variables") or {}).get("weather_text")
        for row in _cwa_forecast_rows(result, window_start=window_start, window_end=window_end)
        if (row.get("variables") or {}).get("weather_text")
    })


def _cwa_township_available(
    result: Dict[str, Any],
    *,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> bool:
    """Only fresh, non-empty township forecasts covering the window provide text risk control."""
    available = bool(
        int(result.get("record_count") or 0) > 0
        and (result.get("freshness") or {}).get("fresh") is True
    )
    if not available or window_start is None or window_end is None:
        return available
    return bool(_cwa_forecast_rows(result, window_start=window_start, window_end=window_end))


def _normalize_open_meteo_time(ts_str: str) -> str:
    if "+" in ts_str or ts_str.endswith("Z"):
        return ts_str
    return f"{ts_str}:00+08:00" if len(ts_str) == 16 else f"{ts_str}+08:00"


def forecast_days_for_window(window_end: str, *, now: Optional[datetime] = None) -> int:
    """Choose Open-Meteo horizon from the requested case window.

    Open-Meteo accepts up to 16 days.  The lower bound keeps same-day cases
    valid while the upper bound makes an unsupported request fail closed in
    capture rather than silently using a seven-day response.
    """
    end = datetime.fromisoformat(window_end)
    if end.tzinfo is None: end = end.replace(tzinfo=TZ_TST)
    current = now or datetime.now(TZ_TST)
    if current.tzinfo is None: current = current.replace(tzinfo=TZ_TST)
    end_date = end.astimezone(TZ_TST).date()
    current_date = current.astimezone(TZ_TST).date()
    return max(1, min(16, (end_date - current_date).days + 1))


class WeatherCollectorService:
    """Stateful collector orchestrating acquisition, validation, persistence, and decisioning."""

    def __init__(
        self,
        config: Optional[CollectorConfig] = None,
        *,
        env: Optional[Dict[str, str]] = None,
        urlopen_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.config = config or load_config(env=env)
        self._secrets = tuple(get_secret_values(env))
        self._urlopen_fn = urlopen_fn
        self.cooldown = CooldownTracker()
        self.store = AppendOnlyStore(self.config.db_path)
        self.cwa = CWAClient(env=env, cooldown=self.cooldown, urlopen_fn=urlopen_fn)
        self._lock = threading.Lock()
        self._cache: Dict[str, Any] = {}
        self._last_good_forecasts: Dict[str, Dict[str, Any]] = {}
        self._last_station_metadata: Dict[str, Dict[str, Any]] = {}
        self._images: Dict[str, Tuple[bytes, str]] = {}
        self.case_store = FileSnapshotStore(self.config.data_dir)

    def fetch_open_meteo_model(
        self, model: str, *, run_id: str, target=None,
        window_start: Optional[str] = None, window_end: Optional[str] = None,
        case_id: Optional[str] = None, now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        started_at = utc_now_iso()
        t = target or self.config.target
        effective_window_start = window_start or self.config.window_start
        effective_window_end = window_end or self.config.window_end
        effective_case_id = case_id or t.case_id
        params = {
            "latitude": round(t.latitude, 4),
            "longitude": round(t.longitude, 4),
            "elevation": round(t.elevation_m, 1),
            "hourly": ",".join(OPEN_METEO_FIELDS),
            "models": model,
            "timezone": "Asia/Taipei",
            "wind_speed_unit": "ms",
            "forecast_days": forecast_days_for_window(effective_window_end, now=now),
            "past_days": 1,
        }
        url = OPEN_METEO_BASE + "?" + urlencode(params)
        try:
            raw, meta = fetch_with_retry(
                url,
                timeout=20,
                max_retries=2,
                cooldown=self.cooldown,
                source_key=f"open_meteo:{model}",
                extra_secrets=self._secrets,
                urlopen_fn=self._urlopen_fn,
            )
            payload = json.loads(raw.decode("utf-8"))
            hourly = payload.get("hourly") or {}
            times = hourly.get("time") or []
            if not times or any(len(hourly.get(k, [])) != len(times) for k in OPEN_METEO_FIELDS):
                raise ValueError("Missing or mismatched Open-Meteo hourly fields")

            expected_slots = generate_expected_hourly_slots(
                effective_window_start, effective_window_end
            )
            expected_set = set(expected_slots)
            target_rows: List[Dict[str, Any]] = []
            inserted = 0
            deduped = 0

            for idx, ts_raw in enumerate(times):
                valid_time = _normalize_open_meteo_time(ts_raw)
                variables = {
                    "temperature_c": hourly["temperature_2m"][idx],
                    "dew_point_c": hourly["dew_point_2m"][idx],
                    "relative_humidity_pct": hourly["relative_humidity_2m"][idx],
                    "cloud_cover_pct": hourly["cloud_cover"][idx],
                    "cloud_cover_low_pct": hourly["cloud_cover_low"][idx],
                    "cloud_cover_mid_pct": hourly["cloud_cover_mid"][idx],
                    "cloud_cover_high_pct": hourly["cloud_cover_high"][idx],
                    "precipitation_mm": hourly["precipitation"][idx],
                    "wind_speed_ms": hourly["wind_speed_10m"][idx],
                    "wind_direction_deg": hourly["wind_direction_10m"][idx],
                    "gust_speed_ms": hourly["wind_gusts_10m"][idx],
                }
                rec = {
                    "case_id": effective_case_id,
                    "source": "open_meteo",
                    "model": model,
                    "location_key": f"case:{effective_case_id}:elev_{int(round(t.elevation_m))}m",
                    "issue_time": None,
                    "run_time": None,  # Open-Meteo does not expose authoritative model_init_utc
                    "valid_time": valid_time,
                    "acquired_at": meta["acquired_at"],
                    "variables": variables,
                    "payload_sha256": meta["sha256"],
                    "provenance": {
                        "url": meta["url"],
                        "http_status": meta["http_status"],
                        "elevation_used_m": payload.get("elevation"),
                        "model_init_utc": None,
                    },
                }
                ok_schema, errs = validate_forecast_schema(rec)
                if not ok_schema:
                    self.store.record_failure(
                        source="open_meteo",
                        dataset_id=model,
                        stage="schema_validation",
                        error_type="SchemaValidationError",
                        error_message=",".join(errs),
                        context={"valid_time": valid_time},
                        extra_secrets=self._secrets,
                    )
                    continue
                was_inserted, _ = self.store.append_forecast(rec)
                if was_inserted:
                    inserted += 1
                else:
                    deduped += 1
                if valid_time in expected_set:
                    target_rows.append({"time": valid_time, **variables})

            complete = len(target_rows) == len(expected_slots) and all(
                row["cloud_cover_pct"] is not None for row in target_rows
            )
            status = "PASS" if complete else "PARTIAL"
            result = {
                **meta,
                "status": status,
                "model": model,
                "model_init_utc": None,
                "location_public": t.public_metadata(),
                "units": payload.get("hourly_units"),
                "target": target_rows,
                "persisted": {"inserted": inserted, "deduplicated": deduped},
            }
            if complete:
                self._last_good_forecasts[model] = result
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source="open_meteo",
                dataset_id=model,
                status=status,
                records_inserted=inserted,
                records_deduplicated=deduped,
                http_status=meta["http_status"],
                latency_ms=meta["latency_ms"],
                extra_secrets=self._secrets,
            )
            return result
        except Exception as exc:
            err_safe = redact_secrets(str(exc), self._secrets)
            self.store.record_failure(
                source="open_meteo",
                dataset_id=model,
                stage="fetch",
                error_type=type(exc).__name__,
                error_message=err_safe,
                extra_secrets=self._secrets,
            )
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source="open_meteo",
                dataset_id=model,
                status="FAIL",
                error=err_safe,
                extra_secrets=self._secrets,
            )
            if model in self._last_good_forecasts:
                return {
                    **self._last_good_forecasts[model],
                    "status": "PARTIAL",
                    "stale": True,
                    "attempted_at": utc_now_iso(),
                    "error": err_safe,
                }
            return {
                "status": "FAIL",
                "model": model,
                "acquired_at": utc_now_iso(),
                "error": err_safe,
            }

    def collect_cwa_observations(self, *, run_id: str) -> Dict[str, Any]:
        started_at = utc_now_iso()
        try:
            obs_bundle = self.cwa.fetch_station_observations(
                dataset_id="O-A0001-001",
                case_id=self.config.target.case_id,
            )
            selection = select_representative_stations(
                self.config.target, obs_bundle["observations"]
            )
            self._last_station_metadata = {
                s["station_id"]: s for s in selection["selected_stations"]
            }
            selected_ids = set(self._last_station_metadata.keys())
            inserted = 0
            deduped = 0
            for obs in obs_bundle["observations"]:
                if obs["station_id"] not in selected_ids:
                    continue
                ok_schema, errs = validate_observation_schema(obs)
                if not ok_schema:
                    self.store.record_failure(
                        source=obs["source"],
                        dataset_id="O-A0001-001",
                        stage="schema_validation",
                        error_type="SchemaValidationError",
                        error_message=",".join(errs),
                        context={"station_id": obs["station_id"]},
                        extra_secrets=self._secrets,
                    )
                    continue
                was_inserted, _ = self.store.append_observation(obs)
                if was_inserted:
                    inserted += 1
                else:
                    deduped += 1

            status = "PASS" if obs_bundle["freshness"]["fresh"] and selected_ids else "PARTIAL"
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source=obs_bundle["meta"]["source_label"],
                dataset_id="O-A0001-001",
                status=status,
                records_inserted=inserted,
                records_deduplicated=deduped,
                http_status=obs_bundle["meta"]["http_status"],
                latency_ms=obs_bundle["meta"]["latency_ms"],
                extra_secrets=self._secrets,
            )
            return {
                "status": status,
                "dataset_id": "O-A0001-001",
                "issue_time": obs_bundle["issue_time"],
                "acquired_at": obs_bundle["acquired_at"],
                "freshness": obs_bundle["freshness"],
                "auth_mode": obs_bundle["meta"]["auth_mode"],
                "fallback_used": obs_bundle["meta"]["fallback_used"],
                "total_taiwan_stations": obs_bundle["station_count"],
                "selection": selection,
                "persisted": {"inserted": inserted, "deduplicated": deduped},
            }
        except Exception as exc:
            err_safe = redact_secrets(str(exc), self._secrets)
            self.store.record_failure(
                source="cwa",
                dataset_id="O-A0001-001",
                stage="fetch",
                error_type=type(exc).__name__,
                error_message=err_safe,
                extra_secrets=self._secrets,
            )
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source="cwa",
                dataset_id="O-A0001-001",
                status="FAIL",
                error=err_safe,
                extra_secrets=self._secrets,
            )
            return {"status": "FAIL", "dataset_id": "O-A0001-001", "error": err_safe}

    def collect_cwa_township_forecast(self, *, run_id: str) -> Dict[str, Any]:
        started_at = utc_now_iso()
        dataset_id = township_dataset_ids(self.config.target.county)["short"]
        try:
            res = self.cwa.fetch_township_forecast(
                dataset_id=dataset_id,
                town_name=self.config.target.town,
                case_id=self.config.target.case_id,
            )
            inserted = 0
            deduped = 0
            for rec in res["forecasts"]:
                ok_schema, _ = validate_forecast_schema(rec)
                if not ok_schema:
                    continue
                was_inserted, _ = self.store.append_forecast(rec)
                if was_inserted:
                    inserted += 1
                else:
                    deduped += 1
            status = "PASS" if res["freshness"]["fresh"] and res["record_count"] > 0 else "PARTIAL"
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source=res["meta"]["source_label"],
                dataset_id=dataset_id,
                status=status,
                records_inserted=inserted,
                records_deduplicated=deduped,
                http_status=res["meta"]["http_status"],
                latency_ms=res["meta"]["latency_ms"],
                extra_secrets=self._secrets,
            )
            return {
                "status": status,
                "dataset_id": dataset_id,
                "town_name": res["town_name"],
                "issue_time": res["issue_time"],
                "acquired_at": res["acquired_at"],
                "freshness": res["freshness"],
                "record_count": res["record_count"],
                "persisted": {"inserted": inserted, "deduplicated": deduped},
                "sample_weather_texts": _cwa_weather_texts(res),
            }
        except Exception as exc:
            err_safe = redact_secrets(str(exc), self._secrets)
            self.store.record_failure(
                source="cwa",
                dataset_id=dataset_id,
                stage="fetch",
                error_type=type(exc).__name__,
                error_message=err_safe,
                extra_secrets=self._secrets,
            )
            self.store.record_collection_run(
                run_id=run_id,
                started_at=started_at,
                finished_at=utc_now_iso(),
                source="cwa",
                dataset_id=dataset_id,
                status="FAIL",
                error=err_safe,
                extra_secrets=self._secrets,
            )
            return {"status": "FAIL", "dataset_id": dataset_id, "error": err_safe}

    def collect_satellite(self, *, run_id: str) -> Dict[str, Any]:
        started_at = utc_now_iso()
        products: Dict[str, Any] = {}
        inserted = 0
        deduped = 0
        any_pass = False
        for ds_id in ("O-B0028-003", "O-B0032-004"):
            rec, img_bytes = acquire_cwa_satellite(
                ds_id,
                save_dir=self.config.satellite_dir,
                cooldown=self.cooldown,
                urlopen_fn=self._urlopen_fn,
            )
            products[ds_id] = rec
            if rec["status"] in ("PASS", "PARTIAL") and img_bytes is not None:
                any_pass = any_pass or (rec["status"] == "PASS")
                mime = "image/png" if rec.get("image_format") == "PNG" else "image/jpeg"
                self._images[ds_id] = (img_bytes, mime)
                if ds_id == "O-B0028-003":
                    self._images["cwa"] = (img_bytes, mime)
                was_inserted, _ = self.store.append_satellite(rec)
                if was_inserted:
                    inserted += 1
                else:
                    deduped += 1
            else:
                self.store.record_failure(
                    source="cwa_s3_satellite",
                    dataset_id=ds_id,
                    stage="acquire",
                    error_type="SatelliteAcquisitionError",
                    error_message=str(rec.get("error") or rec["quality"].get("reason")),
                    extra_secrets=self._secrets,
                )

        overall = "PASS" if any_pass else ("PARTIAL" if inserted + deduped > 0 else "FAIL")
        self.store.record_collection_run(
            run_id=run_id,
            started_at=started_at,
            finished_at=utc_now_iso(),
            source="cwa_s3_satellite",
            dataset_id="O-B0028-003+O-B0032-004",
            status=overall,
            records_inserted=inserted,
            records_deduplicated=deduped,
            extra_secrets=self._secrets,
        )
        return {"status": overall, "products": products, "persisted": {"inserted": inserted, "deduplicated": deduped}}

    def collect_all(self, *, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            if (
                not force
                and self._cache
                and (time.monotonic() - self._cache["monotonic"]) < self.config.cache_ttl_seconds
            ):
                return self._cache["data"]

            run_id = f"run-{uuid.uuid4().hex[:12]}"
            with ThreadPoolExecutor(max_workers=5) as pool:
                f_gfs = pool.submit(self.fetch_open_meteo_model, "gfs_seamless", run_id=run_id)
                f_ec = pool.submit(self.fetch_open_meteo_model, "ecmwf_ifs025", run_id=run_id)
                f_obs = pool.submit(self.collect_cwa_observations, run_id=run_id)
                f_town = pool.submit(self.collect_cwa_township_forecast, run_id=run_id)
                f_sat = pool.submit(self.collect_satellite, run_id=run_id)

                forecasts = [f_gfs.result(), f_ec.result()]
                obs_res = f_obs.result()
                town_res = f_town.result()
                sat_res = f_sat.result()

            expected_slots = generate_expected_hourly_slots(
                self.config.window_start, self.config.window_end
            )
            model_clouds = {
                f["model"]: [row.get("cloud_cover_pct") for row in (f.get("target") or [])]
                for f in forecasts
                if "model" in f
            }
            model_freshness = {
                f["model"]: (
                    f.get("status") in ("PASS", "PARTIAL")
                    and not f.get("stale", False)
                    and check_freshness(f.get("acquired_at"), max_age_seconds=3600)["fresh"]
                )
                for f in forecasts
                if "model" in f
            }
            obs_fresh = bool(obs_res.get("freshness", {}).get("fresh"))
            obs_count = len((obs_res.get("selection") or {}).get("selected_stations") or [])

            dec = guarded_decision(
                case_id=self.config.target.case_id,
                window_start=self.config.window_start,
                window_end=self.config.window_end,
                expected_hours=len(expected_slots),
                model_clouds=model_clouds,
                model_freshness=model_freshness,
                station_obs_fresh=obs_fresh,
                station_obs_count=obs_count,
                # collect_all has no case-specific township window; preserve its
                # historical first-12-row behavior and let case capture apply filtering.
                cwa_weather_texts=town_res.get("sample_weather_texts") or [],
                cwa_township_available=_cwa_township_available(town_res),
            )
            self.store.append_decision(dec)

            cwa_primary_sat = (sat_res.get("products") or {}).get("O-B0028-003", {})
            data = {
                "schema": "dds.weather.collector.v2",
                "run_id": run_id,
                "retrieved_at": utc_now_iso(),
                "config": self.config.public_summary(),
                "forecasts": forecasts,
                "cwa_observations": obs_res,
                "cwa_township_forecast": town_res,
                "cwa_satellite": cwa_primary_sat,
                "satellite": sat_res,
                "decision": dec,
                "storage_counts": self.store.table_counts(),
                "reliability": self.store.get_reliability_metrics(window_days=7),
            }
            self._cache = {"monotonic": time.monotonic(), "data": data}
            return data

    def _resolve_station_metadata(self, obs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        if self._last_station_metadata:
            return dict(self._last_station_metadata)
        latest_with_coords: Dict[str, Dict[str, Any]] = {}
        for row in obs:
            sid = row.get("station_id")
            if sid and row.get("station_lat") is not None and row.get("station_lon") is not None:
                latest_with_coords[sid] = row
        if not latest_with_coords:
            return {}
        selection = select_representative_stations(
            self.config.target, list(latest_with_coords.values())
        )
        return {s["station_id"]: s for s in selection["selected_stations"]}

    def build_backtest_report(self) -> Dict[str, Any]:
        expected_slots = generate_expected_hourly_slots(
            self.config.window_start, self.config.window_end
        )
        obs = self.store.query_observations(case_id=self.config.target.case_id)
        fcsts = self.store.query_forecasts(case_id=self.config.target.case_id)
        decs = self.store.query_decisions(case_id=self.config.target.case_id)
        station_meta_map = self._resolve_station_metadata(obs)
        point_policy = PointPairingPolicy(
            max_distance_km=self.config.pairing_max_distance_km,
            max_abs_elevation_diff_m=self.config.pairing_max_elevation_diff_m,
            allowed_station_roles=self.config.pairing_allowed_station_roles,
        )
        expected_locations = expected_location_keys_for_target(self.config.target, self.config.pairing_location_station_map)
        return run_backtest_report(
            case_id=self.config.target.case_id,
            window_start=self.config.window_start,
            window_end=self.config.window_end,
            expected_hours=expected_slots,
            observations=obs,
            forecasts=fcsts,
            decisions=decs,
            station_metadata=station_meta_map,
            location_station_map=self.config.pairing_location_station_map,
            target_location=self.config.target,
            point_pairing_policy=point_policy,
            required_variables=DEFAULT_REQUIRED_VARIABLES,
            expected_station_ids=(),
            expected_models=DEFAULT_EXPECTED_MODELS,
            expected_location_keys=expected_locations,
            expected_pairings=DEFAULT_EXPECTED_PAIRINGS,
        )

    def _capture_case(self, spec: Dict[str, Any], slot: str, captured_at: datetime, timing: str) -> Dict[str, Any]:
        """Capture callback used by the scheduler for the configured case.

        The normal service acquisition remains the source of truth; this
        adapter only reshapes its latest rows into the immutable snapshot
        contract.  Missing rows are retained as missing and therefore produce
        HOLD/INCOMPLETE rather than a synthetic forecast.
        """
        resolved = spec.get("resolved") or {}
        target = __import__("config", fromlist=["TargetLocation"]).TargetLocation(
            case_id=spec["case_id"], region_label=spec.get("place_query", "case"),
            county=resolved["county"], town=resolved["town"],
            latitude=float(resolved["latitude"]), longitude=float(resolved["longitude"]),
            elevation_m=float(resolved["elevation_m"]), coord_precision="private_exact", elevation_source="case_spec",
        )
        run_id = f"case-{spec['case_id']}-{slot}-{int(captured_at.timestamp())}"
        forecasts = []
        for model in ("gfs_seamless", "ecmwf_ifs025"):
            try:
                forecasts.append(self.fetch_open_meteo_model(
                    model, run_id=run_id, target=target,
                    window_start=spec["window_start"], window_end=spec["window_end"], case_id=spec["case_id"],
                ))
            except Exception as exc:
                self.store.record_failure(source="open_meteo", dataset_id=model, stage="case_capture",
                                          error_type=type(exc).__name__,
                                          error_message=redact_secrets(str(exc), self._secrets),
                                          extra_secrets=self._secrets)
                forecasts.append({"model": model, "status": "FAIL", "target": []})
        rows = []
        models = {}
        location_key = f"case:{spec['case_id']}:elev_{round(float(resolved['elevation_m']))}m"
        for forecast in forecasts:
            model = forecast.get("model")
            target_rows = [{"case_id": spec["case_id"], "model": model,
                            "location_key": location_key, "valid_time": r.get("time"),
                            "variables": {k: v for k, v in r.items() if k != "time"}}
                           for r in (forecast.get("target") or [])]
            models[model] = target_rows
            rows.extend(target_rows)

        cwa_datasets = spec.get("cwa_datasets") or {}
        cwa_results = []
        for candidate in (cwa_datasets.get("short"), cwa_datasets.get("week")):
            if not candidate:
                continue
            try:
                candidate_result = self.cwa.fetch_township_forecast(
                    dataset_id=candidate, town_name=resolved["town"], case_id=spec["case_id"]
                )
                candidate_rows = list(candidate_result.get("forecasts") or [])
                models[f"cwa_{candidate}"] = candidate_rows
                rows.extend(candidate_rows)
                cwa_results.append((candidate, candidate_result))
            except Exception as exc:
                self.store.record_failure(source="cwa", dataset_id=candidate, stage="case_capture",
                                          error_type=type(exc).__name__,
                                          error_message=redact_secrets(str(exc), self._secrets),
                                          extra_secrets=self._secrets)
                models[f"cwa_{candidate}"] = []
        contributing = []
        for candidate, result in cwa_results:
            if (result.get("freshness") or {}).get("fresh") is not True:
                continue
            window_rows = _cwa_forecast_rows(result, window_start=spec["window_start"], window_end=spec["window_end"])
            if window_rows:
                contributing.append((candidate, result, window_rows))
        cwa_dataset_used = "+".join(candidate for candidate, _, _ in contributing) or None
        cwa_result = {
            "forecasts": [row for _, _, window_rows in contributing for row in window_rows],
            "record_count": sum(len(result.get("forecasts") or []) for _, result, _ in contributing),
            "freshness": {"fresh": bool(contributing)},
            "status": "PASS" if contributing else "FAIL",
        }
        observations = {"observations": [], "freshness": {"fresh": False}}
        try:
            observations = self.cwa.fetch_station_observations(case_id=spec["case_id"])
        except Exception as exc:
            self.store.record_failure(source="cwa", dataset_id="O-A0001-001", stage="case_capture",
                                      error_type=type(exc).__name__,
                                      error_message=redact_secrets(str(exc), self._secrets),
                                      extra_secrets=self._secrets)
        required = ("cloud_cover_pct", "precipitation_mm", "wind_speed_ms", "temperature_c", "relative_humidity_pct")
        first_variables = {}
        numeric_rows = [r for model, series in models.items() if not model.startswith("cwa_") for r in series]
        for name in required:
            values = [r.get("variables", {}).get(name) for r in numeric_rows]
            first_variables[name] = values[0] if values and all(value is not None for value in values) else None
        payload = {"forecast_rows": rows, "variables": first_variables, "models": models,
                   "expected_hours": len(generate_expected_hourly_slots(spec["window_start"], spec["window_end"])),
                   "station_obs_count": len(observations.get("observations") or []),
                   "station_obs_fresh": bool((observations.get("freshness") or {}).get("fresh")),
                   "cwa_weather_texts": _cwa_weather_texts(
                       cwa_result, window_start=spec["window_start"], window_end=spec["window_end"]
                   ),
                   "cwa_township_available": _cwa_township_available(
                       cwa_result, window_start=spec["window_start"], window_end=spec["window_end"]
                   ),
                   "cwa_township_dataset_used": cwa_dataset_used}
        return capture_snapshot(spec, slot, captured_at, type("ServiceCapture", (), {"fetch": lambda _self, *_args: payload})())

    def tick_cases(self, *, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Run due case slots; no-op when no locally persisted cases exist."""
        root = self.config.data_dir / "cases"
        if not root.exists(): return []
        current = now or datetime.now(TZ_TST)
        out: List[Dict[str, Any]] = []
        for case_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            try:
                spec = self.case_store.get_spec(case_dir.name)
                out.extend(scheduler_tick(spec, self.case_store, current, self._capture_case))
            except Exception as exc:
                out.append({"case_id": case_dir.name, "status": "INTEGRITY_FAIL",
                            "error": redact_secrets(str(exc), self._secrets)})
        return out


def make_handler(service: WeatherCollectorService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # pragma: no cover
            # Emit structured, redacted logs instead of raw default stderr output
            msg = redact_secrets(format % args, service._secrets)
            print(json.dumps({"event": "http_access", "message": msg}, ensure_ascii=False), flush=True)

        def send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_bytes(self, status: int, body: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:
            path = urlparse(self.path).path
            known = {
                "/",
                "/health",
                "/forecast",
                "/observations",
                "/satellite",
                "/decision",
                "/backtest",
                "/metrics/reliability",
            }
            self.send_response(200 if path in known else 404)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/cases":
                root = service.config.data_dir / "cases"
                ids = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else []
                return self.send_json(200, {"cases": ids})
            if path.startswith("/cases/"):
                parts = path.strip("/").split("/")
                if len(parts) >= 2:
                    case_id = parts[1]
                    try:
                        if len(parts) == 2: return self.send_json(200, service.case_store.public_spec(case_id))
                        if parts[2] == "snapshots": return self.send_json(200, {"snapshots": service.case_store.list(case_id)})
                        if parts[2] in ("score", "review"):
                            spec = service.case_store.get_spec(case_id)
                            snaps = [service.case_store.get(case_id+":"+s) for s in service.case_store.list(case_id)]
                            observations = service.store.query_observations(case_id=case_id)
                            compared = compare_case(spec, snaps, observations)
                            if parts[2] == "score": return self.send_json(200, compared)
                            return self.send_json(200, build_review(spec, compared.get("scores", [])))
                        if parts[2] == "export": return self.send_json(200, {"spec": service.case_store.public_spec(case_id), "snapshots":[service.case_store.get(case_id+":"+s) for s in service.case_store.list(case_id)], "events":service.case_store.read_events(case_id)})
                    except (KeyError, FileNotFoundError, ValueError): return self.send_json(404, {"error":"case not found"})
            if path == "/health":
                return self.send_json(
                    200,
                    {
                        "status": "ok",
                        "schema": "dds.weather.collector.v2",
                        "cwa_api_key_present": service.config.cwa_api_key_present,
                        "storage_counts": service.store.table_counts(),
                    },
                )
            if path in ("/", "/forecast"):
                return self.send_json(200, service.collect_all())
            if path == "/observations":
                data = service.collect_all()
                return self.send_json(200, data["cwa_observations"])
            if path == "/satellite":
                data = service.collect_all()
                return self.send_json(200, data["satellite"])
            if path == "/decision":
                data = service.collect_all()
                return self.send_json(200, data["decision"])
            if path == "/backtest":
                return self.send_json(200, service.build_backtest_report())
            if path == "/metrics/reliability":
                return self.send_json(
                    200,
                    {
                        "storage_counts": service.store.table_counts(),
                        "reliability": service.store.get_reliability_metrics(window_days=7),
                    },
                )
            if path in ("/image/cwa", "/image/O-B0028-003", "/image/O-B0032-004"):
                service.collect_all()
                key = "cwa" if path == "/image/cwa" else path.split("/")[-1]
                if key in service._images:
                    body, mime = service._images[key]
                    return self.send_bytes(200, body, mime)
            return self.send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            if path in ("/cases", "/cases/tick"):
                # Write endpoints are intentionally disabled until an owner-approved token is configured.
                return self.send_json(403, {"error": "case write endpoints disabled; use cases_cli.py locally"})
            if path.startswith("/cases/") and path.endswith("/outcome"):
                return self.send_json(403, {"error": "outcome write endpoint disabled; use cases_cli.py locally"})
            return self.send_json(404, {"error": "not found"})

    return Handler


def create_server(
    service: WeatherCollectorService,
    host: str = "0.0.0.0",
    port: Optional[int] = None,
) -> ThreadingHTTPServer:
    bind_port = service.config.port if port is None else port
    return ThreadingHTTPServer((host, bind_port), make_handler(service))


def refresh_once(service: WeatherCollectorService) -> List[Dict[str, Any]]:
    """Run one background refresh cycle, including due case snapshots."""
    service.collect_all(force=True)
    return service.tick_cases()


def run_refresh_loop(service: WeatherCollectorService, *, sleep_fn: Callable[[float], None] = time.sleep,
                     iterations: Optional[int] = None) -> None:
    """Run the background refresh loop with injectable timing for offline tests."""
    count = 0
    while iterations is None or count < iterations:
        refresh_once(service)
        count += 1
        if iterations is None or count < iterations:
            sleep_fn(service.config.refresh_interval_seconds)


if __name__ == "__main__":  # pragma: no cover
    svc = WeatherCollectorService()

    def _refresh_loop() -> None:
        while True:
            try:
                run_refresh_loop(svc, iterations=1)
            except Exception as exc:
                print(json.dumps({"event": "refresh_error", "error": redact_secrets(str(exc), svc._secrets)}, ensure_ascii=False), flush=True)
            time.sleep(svc.config.refresh_interval_seconds)

    threading.Thread(target=_refresh_loop, daemon=True).start()
    create_server(svc).serve_forever()
