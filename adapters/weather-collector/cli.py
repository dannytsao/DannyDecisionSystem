"""CLI evidence generator for WP-01 through WP-08.

Executes live CWA & satellite probes, historical archive backfill (WP-03),
append-only SQLite persistence (WP-04), backtest evaluation (WP-07), and
offline policy comparison (WP-08), writing strictly redacted public-safe JSON
evidence files under `adapters/weather-collector/evidence/`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict

from app import WeatherCollectorService
from backfill import generate_expected_hourly_slots, run_backfill
from backtest import PointPairingPolicy, run_backtest_report
from config import DEFAULT_EXPECTED_MODELS, DEFAULT_REQUIRED_VARIABLES, expected_location_keys_for_target, load_config
from decision import run_policy_comparison_suite
from reliability import utc_now_iso


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_live_evidence_capture(evidence_dir: Path, *, include_auto_archive: bool = False) -> Dict[str, Any]:
    cfg = load_config()
    svc = WeatherCollectorService(cfg)

    # WP-01: Credential probe + real CWA O-A0001-001, O-A0003-001, F-D0047-013 probes
    rest_probe = svc.cwa.probe_rest_credential("O-A0001-001")
    obs_a0001 = svc.cwa.fetch_station_observations(dataset_id="O-A0001-001", case_id=cfg.target.case_id)
    obs_a0003 = svc.cwa.fetch_station_observations(dataset_id="O-A0003-001", case_id=cfg.target.case_id)
    fcst_dahu = svc.cwa.fetch_township_forecast(
        dataset_id="F-D0047-013", town_name=cfg.target.town, case_id=cfg.target.case_id
    )

    # Full collector cycle (persists into SQLite for WP-04/05/06/07/08)
    collect_res = svc.collect_all(force=True)
    selection = collect_res["cwa_observations"].get("selection") or {}
    selected_stations = selection.get("selected_stations") or []

    wp01 = {
        "schema": "dds.weather.wp01_evidence.v1",
        "captured_at": utc_now_iso(),
        "case_id": cfg.target.case_id,
        "cwa_rest_credential_probe": rest_probe,
        "datasets_tested": {
            "O-A0001-001": {
                "auth_mode": obs_a0001["meta"]["auth_mode"],
                "url": obs_a0001["meta"]["url"],
                "http_status": obs_a0001["meta"]["http_status"],
                "last_modified": obs_a0001["meta"]["last_modified"],
                "issue_time": obs_a0001["issue_time"],
                "acquired_at": obs_a0001["acquired_at"],
                "sha256": obs_a0001["meta"]["sha256"],
                "station_count": obs_a0001["station_count"],
                "freshness": obs_a0001["freshness"],
                "sample_representative_stations": [
                    {
                        "station_id": s["station_id"],
                        "station_name": s["station_name"],
                        "obs_time": s["obs_time"],
                        "station_alt_m": s["station_alt_m"],
                        "variables": s["latest_sample"],
                    }
                    for s in selected_stations[:5]
                ],
            },
            "O-A0003-001": {
                "auth_mode": obs_a0003["meta"]["auth_mode"],
                "url": obs_a0003["meta"]["url"],
                "http_status": obs_a0003["meta"]["http_status"],
                "last_modified": obs_a0003["meta"]["last_modified"],
                "issue_time": obs_a0003["issue_time"],
                "acquired_at": obs_a0003["acquired_at"],
                "sha256": obs_a0003["meta"]["sha256"],
                "station_count": obs_a0003["station_count"],
                "freshness": obs_a0003["freshness"],
            },
            "F-D0047-013": {
                "auth_mode": fcst_dahu["meta"]["auth_mode"],
                "url": fcst_dahu["meta"]["url"],
                "http_status": fcst_dahu["meta"]["http_status"],
                "last_modified": fcst_dahu["meta"]["last_modified"],
                "issue_time": fcst_dahu["issue_time"],
                "acquired_at": fcst_dahu["acquired_at"],
                "sha256": fcst_dahu["meta"]["sha256"],
                "town_name": fcst_dahu["town_name"],
                "record_count": fcst_dahu["record_count"],
                "freshness": fcst_dahu["freshness"],
                "sample_first_3_hours": [
                    {"valid_time": r["valid_time"], "variables": r["variables"]}
                    for r in fcst_dahu["forecasts"][:3]
                ],
            },
        },
    }
    _write_json(evidence_dir / "wp01_cwa_probe.json", wp01)

    # WP-02: Representative station selection evidence (public-safe rounded coords, no private POI name/address)
    wp02 = {
        "schema": "dds.weather.wp02_station_selection.v1",
        "captured_at": utc_now_iso(),
        **selection,
        "pilot_comparison_note": (
            "PR #9 pilot used approximate valley coordinates (24.42, 120.87, DEM 282m) with manual 754m override, "
            "which is ~5.4 km away and ~447 m lower in DEM terrain than the mid-elevation hillside target (~730-754m)."
        ),
    }
    _write_json(evidence_dir / "wp02_station_selection.json", wp02)

    # WP-03: Backfill for BT-0001 window + parser verification against prior available date (2026-12-13)
    manned_ids = ["467280", "467490", "467571"]
    auto_ids = [s["station_id"] for s in selected_stations if s["selection_role"] != "synoptic_archive_reference"]
    bf_bt0001 = run_backfill(
        svc.cwa,
        case_id=cfg.target.case_id,
        window_start_iso=cfg.window_start,
        window_end_iso=cfg.window_end,
        manned_station_ids=manned_ids,
        auto_station_ids=auto_ids,
        include_auto_archive=include_auto_archive,
    )
    # Persist backfill records (including explicit MISSING_PUBLICATION_DELAY rows) into append-only SQLite
    for rec in bf_bt0001["manned_archive"]["records"]:
        svc.store.append_observation(rec)
    if bf_bt0001.get("auto_archive"):
        for rec in bf_bt0001["auto_archive"]["records"]:
            svc.store.append_observation(rec)

    # Verify parser on real historical window already published in C-B0024-001 (2026-12-13 20:00..2026-12-14 00:00)
    bf_verify = run_backfill(
        svc.cwa,
        case_id="VERIFY-CB0024-20261213",
        window_start_iso="2026-12-13T20:00:00+08:00",
        window_end_iso="2026-12-14T00:00:00+08:00",
        manned_station_ids=manned_ids,
        include_auto_archive=False,
    )
    wp03 = {
        "schema": "dds.weather.wp03_backfill.v1",
        "captured_at": utc_now_iso(),
        "bt0001_backfill": {
            "case_id": bf_bt0001["case_id"],
            "window_start": bf_bt0001["window_start"],
            "window_end": bf_bt0001["window_end"],
            "substituted_with_forecast": False,
            "codis_probe": bf_bt0001["codis_probe"],
            "manned_archive_summary": {
                k: v for k, v in bf_bt0001["manned_archive"].items() if k != "records"
            },
            "auto_archive_summary": (
                {k: v for k, v in bf_bt0001["auto_archive"].items() if k != "records"}
                if bf_bt0001.get("auto_archive")
                else "skipped_by_flag_or_awaiting_publication_cycle"
            ),
        },
        "parser_verification_on_published_archive_20261213": {
            k: v for k, v in bf_verify["manned_archive"].items() if k != "records"
        },
        "parser_verification_sample_records": bf_verify["manned_archive"]["records"][:3],
    }
    _write_json(evidence_dir / "wp03_backfill_bt0001.json", wp03)

    # WP-05: Satellite acquisition & quality evidence (strip local absolute paths for public hygiene)
    sat_products_public = {}
    for ds_id, rec in (collect_res["satellite"].get("products") or {}).items():
        clean = dict(rec)
        if clean.get("artifact_path"):
            clean["artifact_filename"] = Path(clean["artifact_path"]).name
            clean.pop("artifact_path", None)
        sat_products_public[ds_id] = clean
    wp05 = {
        "schema": "dds.weather.wp05_satellite.v1",
        "captured_at": utc_now_iso(),
        "status": collect_res["satellite"]["status"],
        "products": sat_products_public,
    }
    _write_json(evidence_dir / "wp05_satellite_check.json", wp05)

    # WP-07: Reproducible BT-0001 backtest report
    station_meta_map = {s["station_id"]: s for s in selected_stations}
    expected_slots = generate_expected_hourly_slots(cfg.window_start, cfg.window_end)
    point_policy = PointPairingPolicy(
        max_distance_km=cfg.pairing_max_distance_km,
        max_abs_elevation_diff_m=cfg.pairing_max_elevation_diff_m,
        allowed_station_roles=cfg.pairing_allowed_station_roles,
    )
    expected_locations = expected_location_keys_for_target(cfg.target, cfg.pairing_location_station_map)
    expected_pairings = {
        model: {
            loc: tuple(sid for sid, meta in station_meta_map.items()
                       if not loc.startswith("township:") or meta.get("town") == cfg.target.town)
            for loc in expected_locations
        }
        for model in DEFAULT_EXPECTED_MODELS
    }
    bt0001_report = run_backtest_report(
        case_id=cfg.target.case_id,
        window_start=cfg.window_start,
        window_end=cfg.window_end,
        expected_hours=expected_slots,
        observations=svc.store.query_observations(case_id=cfg.target.case_id),
        forecasts=svc.store.query_forecasts(case_id=cfg.target.case_id),
        decisions=svc.store.query_decisions(case_id=cfg.target.case_id),
        station_metadata=station_meta_map,
        location_station_map=cfg.pairing_location_station_map,
        target_location=cfg.target,
        point_pairing_policy=point_policy,
        required_variables=DEFAULT_REQUIRED_VARIABLES,
        expected_station_ids=(),
        expected_models=DEFAULT_EXPECTED_MODELS,
        expected_location_keys=expected_locations,
        expected_pairings=expected_pairings,
    )
    _write_json(evidence_dir / "wp07_bt0001_report.json", bt0001_report)

    # WP-08: Offline independent policy comparison
    wp08 = run_policy_comparison_suite()
    _write_json(evidence_dir / "wp08_policy_comparison.json", wp08)

    return {
        "wp01_rest_status": rest_probe["rest_status"],
        "wp01_o_a0001_stations": obs_a0001["station_count"],
        "wp02_selected_count": len(selected_stations),
        "wp03_bt0001_status": bf_bt0001["manned_archive"]["status"],
        "wp03_verify_20261213_status": bf_verify["manned_archive"]["status"],
        "wp05_status": collect_res["satellite"]["status"],
        "wp07_bt0001_status": bt0001_report["status"],
        "wp08_all_passed": wp08["all_cases_passed"],
        "storage_counts": svc.store.table_counts(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="DDS Weather Collector evidence runner")
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "evidence",
    )
    parser.add_argument("--include-auto-archive", action="store_true")
    args = parser.parse_args()
    summary = run_live_evidence_capture(args.evidence_dir, include_auto_archive=args.include_auto_archive)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
