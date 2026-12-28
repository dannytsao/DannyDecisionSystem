"""Injectable, offline-capable forecast capture for prejudgment snapshots.

The client boundary deliberately contains no HTTP implementation: production adapters can
wrap WeatherCollectorService, while tests use FixtureCaptureClient.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Mapping, Protocol
from decision import guarded_decision
from config import get_cwa_api_key

REQUIRED_VARIABLES = ("cloud_cover_pct", "precipitation_mm", "wind_speed_ms", "temperature_c", "relative_humidity_pct")

class ForecastCaptureClient(Protocol):
    def fetch(self, spec: Mapping[str, Any], slot: str, captured_at: datetime) -> Mapping[str, Any]: ...

class FixtureCaptureClient:
    def __init__(self, payloads: Mapping[str, Mapping[str, Any]]): self.payloads = payloads
    def fetch(self, spec, slot, captured_at): return self.payloads.get(slot, {})


def _parse_time(value: str, default_tz=timezone(timedelta(hours=8))) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=default_tz)


def capture_station_observations(
    spec: Mapping[str, Any], now: datetime, client: Any, archive_path: str | Path,
) -> dict[str, Any]:
    """Capture current automatic-station observations during the target window only.

    The JSONL archive is append-only; station_id + obs_time is the stable de-duplication key.
    ``client`` is injectable so all tests remain offline.  No post-window backfill is attempted.
    """
    current = now if now.tzinfo else now.replace(tzinfo=timezone(timedelta(hours=8)))
    current = current.astimezone(timezone(timedelta(hours=8)))
    start, end = _parse_time(spec["window_start"]), _parse_time(spec["window_end"])
    if current < start:
        return {"status": "NOOP_BEFORE_WINDOW", "reason": "target window has not started", "captured": 0}
    if current > end:
        path=Path(archive_path); existing_rows=[json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []
        expected={(_parse_time(h), str(s.get("station_id"))) for h in (spec.get("expected_hours") or []) for s in (spec.get("representative_stations") or [])}
        observed={(_parse_time(str(x.get("obs_time"))), str(x.get("station_id"))) for x in existing_rows if x.get("obs_time")}
        missing=sorted({h.isoformat() for h,sid in expected-observed})
        return {"status": "NOOP_AFTER_WINDOW", "reason": "target window ended; no post-window backfill", "captured": 0, "backfill_attempted": False, "missing_hours": missing, "gap_count": len(missing)}
    station_ids = {str(x.get("station_id")) for x in (spec.get("representative_stations") or [])}
    result = client.fetch_station_observations(dataset_id="O-A0001-001", case_id=spec["case_id"])
    rows = [dict(x) for x in (result.get("observations") or []) if str(x.get("station_id")) in station_ids]
    path = Path(archive_path); path.parent.mkdir(parents=True, exist_ok=True)
    existing = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line); existing.add((str(row.get("station_id")), str(row.get("obs_time"))))
            except json.JSONDecodeError:
                continue
    added = []
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            if not row.get("obs_time") or not (start <= _parse_time(str(row["obs_time"])) <= end):
                continue
            key = (str(row.get("station_id")), str(row.get("obs_time")))
            if not row.get("obs_time") or key in existing:
                continue
            row.setdefault("case_id", spec["case_id"])
            row.setdefault("capture_dataset_id", "O-A0001-001")
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            existing.add(key); added.append(row)
    return {"status": "CAPTURED", "captured": len(added), "deduplicated": len(rows) - len(added), "archive": str(path), "issue_time": result.get("issue_time")}

def _rows_from_payload(payload: Mapping[str, Any]):
    rows = list(payload.get("forecast_rows") or [])
    if not rows and payload.get("variables"):
        rows = [{"variables": dict(payload["variables"])}]
    return rows

def capture_snapshot(spec: Mapping[str, Any], slot: str, captured_at: datetime, client: ForecastCaptureClient) -> dict[str, Any]:
    payload = dict(client.fetch(spec, slot, captured_at) or {})
    rows = list(payload.get("forecast_rows") or [])
    variables = dict(payload.get("variables") or {})
    for name in REQUIRED_VARIABLES: variables.setdefault(name, None)
    if not rows and any(value is not None for value in variables.values()):
        row = {"case_id": spec["case_id"], "model": "fixture_ensemble", "location_key": "case:" + spec["case_id"] + ":fixture", "valid_time": spec["window_start"], "variables": dict(variables)}
        stations = spec.get("representative_stations") or []
        if stations: row["station_id"] = stations[0].get("station_id")
        rows = [row]
    models = payload.get("models") or {}
    # CWA township rows remain available for comparison, but they do not
    # publish numeric cloud cover.  Feeding their all-None series into the
    # guarded decision would incorrectly fail an otherwise complete numeric
    # forecast.  Weather text is still passed below and remains a safety input.
    model_clouds = {
        name: [r.get("variables", {}).get("cloud_cover_pct") for r in series]
        for name, series in models.items()
        if not name.startswith("cwa_")
    }
    expected_hours = int(payload.get("expected_hours") or max([len(x) for x in model_clouds.values()] or [1]))
    model_freshness = {name: bool(v.get("fresh", True)) if isinstance(v, dict) else True for name, v in models.items()}
    station_count = int(payload.get("station_obs_count", 1 if payload.get("station_observations", True) else 0))
    decision = guarded_decision(
        case_id=spec["case_id"], window_start=spec["window_start"], window_end=spec["window_end"],
        expected_hours=expected_hours, model_clouds=model_clouds,
        model_freshness=model_freshness, station_obs_fresh=bool(payload.get("station_obs_fresh", True)),
        station_obs_count=station_count, cwa_weather_texts=payload.get("cwa_weather_texts") or [],
        cwa_township_available=payload.get("cwa_township_available"),
        now_iso=captured_at.isoformat(),
    )
    d = decision.get("decision", "HOLD-DATA")
    decision_class = "HOLD" if d in ("HOLD-DATA", "BORDERLINE") else d
    return {
        "variables": variables, "forecast_rows": rows, "models": models,
        "decision": dict(decision, decision_class=decision_class),
        "data_quality": {"coverage_ratio": payload.get("coverage_ratio", 1.0), "missing_variables": [x for x in REQUIRED_VARIABLES if variables[x] is None], "hold_reasons": decision.get("rationale", {}).get("hold_reasons", []), "cwa_township_available": payload.get("cwa_township_available"), "cwa_township_dataset_used": payload.get("cwa_township_dataset_used")},
        "provenance": payload.get("provenance", {"source": "injected_capture_client"}),
    }
