"""Injectable, offline-capable forecast capture for prejudgment snapshots.

The client boundary deliberately contains no HTTP implementation: production adapters can
wrap WeatherCollectorService, while tests use FixtureCaptureClient.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from typing import Any, Mapping, Protocol
from decision import guarded_decision

REQUIRED_VARIABLES = ("cloud_cover_pct", "precipitation_mm", "wind_speed_ms", "temperature_c", "relative_humidity_pct")

class ForecastCaptureClient(Protocol):
    def fetch(self, spec: Mapping[str, Any], slot: str, captured_at: datetime) -> Mapping[str, Any]: ...

class FixtureCaptureClient:
    def __init__(self, payloads: Mapping[str, Mapping[str, Any]]): self.payloads = payloads
    def fetch(self, spec, slot, captured_at): return self.payloads.get(slot, {})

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
