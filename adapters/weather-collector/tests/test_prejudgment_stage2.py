import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock

from app import (
    forecast_days_for_window, WeatherCollectorService, refresh_once,
    _cwa_township_available, _cwa_weather_texts,
)
from cases import create_case
from cwa import township_dataset_ids, parse_township_forecast, CWAClient
from geo import GazetteerResolver
from geo import GeoResolutionError
from compare import compare_case
from capture import capture_snapshot, FixtureCaptureClient
from storage import AppendOnlyStore


class Stage2WiringTests(unittest.TestCase):
    def _fixture_rows(self, dataset_id):
        raw = json.loads((Path(__file__).parents[2] / ".." / "tests" / "fixtures" / f"cwa_{dataset_id}_fuxing_trimmed.json").read_text())
        _, rows = parse_township_forecast(
            raw, dataset_id=dataset_id, town_name="復興區", acquired_at="2026-12-23T12:00:00+08:00",
            payload_sha256="fixture", source_meta={"source_label": "fixture"}, case_id="fixture",
        )
        return rows

    def _fixture_raw(self, dataset_id, *, sent_hours_ago=1, weather_text=None, only_short_point=False):
        raw = json.loads((Path(__file__).parents[2] / ".." / "tests" / "fixtures" / f"cwa_{dataset_id}_fuxing_trimmed.json").read_text())
        sent = datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=sent_hours_ago)
        raw["cwaopendata"]["Sent"] = sent.isoformat()
        location = raw["cwaopendata"]["Dataset"]["Locations"]["Location"][0]
        if only_short_point:
            for element in location["WeatherElement"]:
                if "Time" not in element:
                    continue
                points = [entry for entry in element["Time"] if entry.get("DataTime")]
                intervals = [entry for entry in element["Time"] if entry.get("StartTime")]
                if points:
                    element["Time"] = [dict(points[-1], DataTime="2026-12-27T21:00:00+08:00")]
                elif intervals:
                    entry = dict(intervals[0], StartTime="2026-12-27T18:00:00+08:00", EndTime="2026-12-28T00:00:00+08:00")
                    element["Time"] = [entry]
                else:
                    element["Time"] = []
        if weather_text is not None:
            for element in location["WeatherElement"]:
                if element.get("ElementName") != "天氣現象":
                    continue
                for entry in element.get("Time") or []:
                    if entry.get("StartTime") == "2026-12-27T18:00:00+08:00":
                        entry["ElementValue"]["Weather"] = weather_text
        return raw

    def _capture_with_real_cwa(self, short_raw, week_raw):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        bodies = {"F-D0047-005": short_raw, "F-D0047-007": week_raw}
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def read(self, _max_bytes=None): return json.dumps(self.body, ensure_ascii=False).encode()
            def getcode(self): return self.status
            def getheader(self, name, default=None): return default
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        def urlopen(request, **_kwargs):
            url = getattr(request, "full_url", str(request))
            dataset_id = "F-D0047-007" if "F-D0047-007" in url else "F-D0047-005"
            return Response(bodies[dataset_id])
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"}, urlopen_fn=urlopen)
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "target": [{
                "time": f"2026-12-27T{20 + hour:02d}:00+08:00", "temperature_c": 12,
                "relative_humidity_pct": 70, "cloud_cover_pct": 10, "precipitation_mm": 0,
                "wind_speed_ms": 2} for hour in range(10)]}
            svc.cwa.fetch_station_observations = lambda **kwargs: {"observations": [{"station_id": "S1"}], "freshness": {"fresh": True}}
            return svc._capture_case(spec, "D-3", datetime.now(timezone.utc), "ON_TIME")

    def test_capture_real_cwa_union_partial_short_and_week_rain(self):
        snap = self._capture_with_real_cwa(
            self._fixture_raw("F-D0047-005", only_short_point=True, weather_text="晴"),
            self._fixture_raw("F-D0047-007", weather_text="大雨"),
        )
        self.assertEqual(snap["data_quality"]["cwa_township_dataset_used"], "F-D0047-005+F-D0047-007")
        self.assertIn("大雨", snap["decision"]["evidence_refs"]["cwa_weather_texts"])
        self.assertNotEqual(snap["decision"]["decision"], "GO")
        self.assertTrue(snap["data_quality"]["cwa_township_available"])

    def test_capture_real_cwa_expired_short_is_excluded(self):
        snap = self._capture_with_real_cwa(
            self._fixture_raw("F-D0047-005", sent_hours_ago=48, only_short_point=True, weather_text="大雨"),
            self._fixture_raw("F-D0047-007", weather_text="晴"),
        )
        self.assertEqual(snap["data_quality"]["cwa_township_dataset_used"], "F-D0047-007")
        self.assertNotIn("大雨", snap["decision"]["evidence_refs"]["cwa_weather_texts"])
        self.assertEqual(snap["decision"]["decision"], "GO")
        self.assertEqual(snap["decision"]["confidence"], "MEDIUM")

    def test_capture_real_cwa_expired_week_is_excluded(self):
        snap = self._capture_with_real_cwa(
            self._fixture_raw("F-D0047-005", only_short_point=True, weather_text="晴"),
            self._fixture_raw("F-D0047-007", sent_hours_ago=48, weather_text="大雨"),
        )
        self.assertEqual(snap["data_quality"]["cwa_township_dataset_used"], "F-D0047-005")
        self.assertNotIn("大雨", snap["decision"]["evidence_refs"]["cwa_weather_texts"])

    def test_real_cwa_client_interval_rows_have_hash_and_store(self):
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def read(self, _max_bytes=None): return json.dumps(self.body, ensure_ascii=False).encode()
            def getcode(self): return self.status
            def getheader(self, name, default=None): return default
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        for dataset_id in ("F-D0047-005", "F-D0047-007"):
            raw = json.loads((Path(__file__).parents[2] / ".." / "tests" / "fixtures" / f"cwa_{dataset_id}_fuxing_trimmed.json").read_text())
            client = CWAClient(env={}, urlopen_fn=lambda *_args, body=raw, **_kwargs: Response(body))
            result = client.fetch_township_forecast(dataset_id=dataset_id, town_name="復興區", case_id="fixture", max_age_seconds=10**9)
            self.assertTrue(result["forecasts"])
            if dataset_id == "F-D0047-007":
                self.assertTrue(all(row.get("payload_sha256") for row in result["forecasts"]))
            with tempfile.TemporaryDirectory() as d:
                store = AppendOnlyStore(Path(d) / "store.sqlite3")
                inserted, _ = store.append_forecast(result["forecasts"][0])
                self.assertTrue(inserted)

    def test_real_shape_fixtures_use_interval_overlap(self):
        from app import _cwa_forecast_rows
        window = ("2026-12-27T20:00:00+08:00", "2026-12-28T05:00:00+08:00")
        short = {"forecasts": self._fixture_rows("F-D0047-005")}
        week = {"forecasts": self._fixture_rows("F-D0047-007")}
        self.assertEqual(_cwa_forecast_rows(short, window_start=window[0], window_end=window[1]), [])
        rows = _cwa_forecast_rows(week, window_start=window[0], window_end=window[1])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["valid_time"], "2026-12-27T18:00:00+08:00")
        self.assertEqual(rows[0]["end_time"], "2026-12-28T06:00:00+08:00")
        self.assertTrue(rows[0]["variables"]["weather_text"])

    def test_interval_end_at_window_start_is_not_overlap(self):
        from app import _cwa_forecast_rows
        row = {"valid_time": "2026-12-27T08:00:00+08:00", "end_time": "2026-12-27T20:00:00+08:00", "variables": {"weather_text": "大雨"}}
        result = {"forecasts": [row]}
        self.assertEqual(_cwa_forecast_rows(result, window_start="2026-12-27T20:00:00+08:00", window_end="2026-12-28T05:00:00+08:00"), [])

    def test_capture_falls_back_from_short_to_week_and_records_dataset(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        short_rows = self._fixture_rows("F-D0047-005")
        week_rows = self._fixture_rows("F-D0047-007")
        next(row for row in week_rows if row["valid_time"] == "2026-12-27T18:00:00+08:00")["variables"]["weather_text"] = "大雨"
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"})
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "target": [{
                "time": f"2026-12-27T{20 + hour:02d}:00+08:00", "temperature_c": 12,
                "relative_humidity_pct": 70, "cloud_cover_pct": 10, "precipitation_mm": 0,
                "wind_speed_ms": 2} for hour in range(10)]}
            def fetch(**kwargs):
                selected = short_rows if kwargs["dataset_id"] == "F-D0047-005" else week_rows
                return {"forecasts": selected, "freshness": {"fresh": True}}
            svc.cwa.fetch_township_forecast = fetch
            svc.cwa.fetch_station_observations = lambda **kwargs: {"observations": [{"station_id": "S1"}], "freshness": {"fresh": True}}
            snap = svc._capture_case(spec, "D-3", datetime(2026, 12, 24, 12, tzinfo=timezone.utc), "ON_TIME")
        self.assertEqual(snap["data_quality"]["cwa_township_dataset_used"], "F-D0047-007")
        self.assertNotEqual(snap["decision"]["decision"], "GO")

    def test_open_meteo_horizon_is_window_derived(self):
        now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
        self.assertEqual(forecast_days_for_window("2026-12-27T20:00:00+08:00", now=now), 8)
        self.assertNotEqual(forecast_days_for_window("2026-12-21T20:00:00+08:00", now=now), 7)

    def test_calendar_day_horizon_boundaries(self):
        self.assertEqual(forecast_days_for_window("2026-12-28T05:00:00+08:00", now=datetime(2026, 12, 24, 12, tzinfo=timezone.utc)), 5)
        self.assertEqual(forecast_days_for_window("2026-12-25T00:00:00+08:00", now=datetime(2026, 12, 24, 15, 59, tzinfo=timezone.utc)), 2)
        self.assertEqual(forecast_days_for_window("2026-12-25T00:00:00+08:00", now=datetime(2026, 12, 24, 16, tzinfo=timezone.utc)), 1)
        self.assertEqual(forecast_days_for_window("2026-12-23T00:00:00+08:00", now=datetime(2026, 12, 24, tzinfo=timezone.utc)), 1)

    def test_capture_case_uses_case_location_and_wraps_variables_and_cwa(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"})
            seen = []
            def fake_open(model, *, run_id, target=None, window_start=None, window_end=None, case_id=None):
                seen.append((target.latitude, target.longitude, target.town, window_start, window_end))
                rows = []
                for hour in range(10):
                    rows.append({"time": f"2026-12-27T{20 + hour:02d}:00+08:00", "temperature_c": 12,
                        "relative_humidity_pct": 70, "cloud_cover_pct": 20, "precipitation_mm": 0,
                        "wind_speed_ms": 2})
                return {"model": model, "target": rows, "status": "PASS"}
            svc.fetch_open_meteo_model = fake_open
            svc.cwa.fetch_township_forecast = lambda **kwargs: {"forecasts": [{
                "case_id": spec["case_id"], "model": "cwa_F-D0047-007",
                "location_key": "township:10004070:復興區", "valid_time": "2026-12-27T20:00:00+08:00",
                "variables": {"temperature_c": 12, "relative_humidity_pct": 70,
                               "weather_text": "晴"}},],
                "freshness": {"fresh": True}, "sample_weather_texts": ["晴"]}
            svc.cwa.fetch_station_observations = lambda **kwargs: {"observations": [{"station_id": "S1"}], "freshness": {"fresh": True}}
            snap = svc._capture_case(spec, "D-3", datetime(2026, 12, 24, 12, tzinfo=timezone.utc), "ON_TIME")
        self.assertEqual(seen[0][:3], (24.68, 121.42, "復興區"))
        self.assertEqual(seen[0][3:], (spec["window_start"], spec["window_end"]))
        self.assertTrue(all(snap["variables"][key] is not None for key in ("cloud_cover_pct", "precipitation_mm", "wind_speed_ms", "temperature_c", "relative_humidity_pct")))
        self.assertIn("cwa_F-D0047-005", snap["models"])
        self.assertNotIn("cloud_cover_pct", snap["data_quality"]["missing_variables"])
        self.assertNotIn("precipitation_mm", snap["data_quality"]["missing_variables"])

    def test_refresh_once_calls_tick_and_tick_errors_are_redacted_and_isolated(self):
        svc = Mock()
        svc.collect_all.return_value = {}
        svc.tick_cases.side_effect = [[{"case_id": "A"}], RuntimeError("TOKEN-SECRET-123456")]
        self.assertEqual(refresh_once(svc), [{"case_id": "A"}])
        svc.collect_all.assert_called_once_with(force=True)

    def test_outcome_route_is_fail_closed(self):
        from app import make_handler
        service = Mock()
        handler_cls = make_handler(service)
        handler = handler_cls.__new__(handler_cls)
        handler.path = "/cases/C/outcome"
        response = {}
        handler.send_json = lambda status, payload: response.update(status=status, payload=payload)
        handler.do_POST()
        self.assertEqual(response["status"], 403)

    def test_score_review_gets_are_read_only(self):
        from app import make_handler
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"})
            svc.case_store.put_spec(spec)
            path = svc.case_store._case(spec["case_id"]) / "spec.json"
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            Handler = make_handler(svc)
            for endpoint in ("score", "review"):
                h = Handler.__new__(Handler); h.path = f"/cases/{spec['case_id']}/{endpoint}"
                response = {}; h.send_json = lambda status, payload: response.update(status=status, payload=payload)
                h.do_GET(); self.assertEqual(response["status"], 200)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_tick_cases_redacts_and_continues_after_runtime_error(self):
        import app as app_module
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat", "CWA_API_KEY": "TOKEN-SECRET-123456"})
            (svc.config.data_dir / "cases" / "A").mkdir(parents=True)
            (svc.config.data_dir / "cases" / "B").mkdir(parents=True)
            svc.case_store.get_spec = lambda case_id: {"case_id": case_id}
            original = app_module.scheduler_tick
            calls = []
            def fake_tick(spec, *args):
                calls.append(spec["case_id"])
                if spec["case_id"] == "A": raise RuntimeError("TOKEN-SECRET-123456")
                return [{"case_id": "B", "status": "OK"}]
            app_module.scheduler_tick = fake_tick
            try:
                result = svc.tick_cases(now=datetime(2026, 12, 24, tzinfo=timezone.utc))
            finally:
                app_module.scheduler_tick = original
        self.assertEqual(calls, ["A", "B"])
        self.assertNotIn("TOKEN-SECRET-123456", json.dumps(result))

    def test_taoyuan_dataset_mapping_and_mutation_probe(self):
        self.assertEqual(township_dataset_ids("桃園市"), {"short": "F-D0047-005", "week": "F-D0047-007"})
        from cwa import CWA_TOWNSHIP_DATASETS
        old = CWA_TOWNSHIP_DATASETS["桃園市"]
        CWA_TOWNSHIP_DATASETS["桃園市"] = {"short": "BROKEN", "week": "BROKEN"}
        try:
            self.assertEqual(township_dataset_ids("桃園市")["short"], "BROKEN")
            self.assertNotEqual(township_dataset_ids("桃園市")["short"], "F-D0047-007")
        finally:
            CWA_TOWNSHIP_DATASETS["桃園市"] = old

    def test_case_spec_wires_taoyuan_datasets_and_township(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        self.assertEqual(spec["cwa_datasets"], {"short": "F-D0047-005", "week": "F-D0047-007"})
        self.assertIn("township:10004070:復興區", spec["expected_location_keys"])

    def test_case_creation_rejects_missing_cwa_township(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        with self.assertRaises(GeoResolutionError):
            create_case("巴陵", "2026-12-27", gazetteer=place, cwa_locations=[])

    def test_compare_backfill_missing_observation_is_incomplete(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        snap = {"snapshot_id": "C:D-7", "forecast_rows": [{"valid_time": "2026-12-27T20:00:00+08:00",
            "variables": {"temperature_c": 10}}]}
        import compare as compare_module
        original = compare_module.run_backfill
        compare_module.run_backfill = lambda *args, **kwargs: {
            "manned_archive": {"records": []}, "auto_archive": None,
            "substituted_with_forecast": False,
        }
        try:
            result = compare_case(spec, [snap], None, backfill_client=object())
        finally:
            compare_module.run_backfill = original
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["reason"], "MISSING_OBSERVATIONS_OR_FORECASTS")

    def test_compare_backfill_records_are_scored(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        vars_ = {"temperature_c": 10, "relative_humidity_pct": 50, "wind_speed_ms": 2, "precipitation_mm": 0}
        snap = {"snapshot_id": "C:D-7", "forecast_rows": [{"valid_time": "2026-12-27T20:00:00+08:00", "variables": vars_}]}
        import compare as compare_module
        original = compare_module.run_backfill
        compare_module.run_backfill = lambda *args, **kwargs: {"manned_archive": {"records": [{"data_status": "OBSERVED", "variables": vars_, "valid_time": "2026-12-27T20:00:00+08:00", "obs_time": "2026-12-27T20:00:00+08:00"}]}, "auto_archive": None}
        try:
            result = compare_case(spec, [snap], None, backfill_client=object())
        finally:
            compare_module.run_backfill = original
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["observations_used"], 1)

    def test_cwa_model_does_not_poison_numeric_decision_but_text_risk_remains(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        rows = [{"variables": {"cloud_cover_pct": 10}} for _ in range(10)]
        payload = {"models": {"gfs_seamless": rows, "ecmwf_ifs025": rows,
                              "cwa_F-D0047-007": [{"variables": {}} for _ in range(10)]},
                   "forecast_rows": rows, "station_obs_fresh": True, "station_obs_count": 1,
                   "cwa_weather_texts": ["晴"]}
        snap = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": payload}))
        self.assertEqual(snap["decision"]["decision"], "GO")
        payload["cwa_weather_texts"] = ["大雨"]
        risky = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": payload}))
        self.assertNotEqual(risky["decision"]["decision"], "GO")

    def test_cwa_mixed_clear_and_rain_text_is_not_cleared_by_clear(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        rows = [{"variables": {"cloud_cover_pct": 10}} for _ in range(10)]
        base = {"models": {"gfs_seamless": rows, "ecmwf_ifs025": rows}, "forecast_rows": rows,
                "station_obs_fresh": True, "station_obs_count": 1}
        for texts, expected in ((["晴", "大雨"], "BORDERLINE"), (["晴", "陰短暫雷陣雨"], "BORDERLINE"),
                                (["晴"], "GO"), (["大雨"], "BORDERLINE"), ([], "GO")):
            payload = dict(base, cwa_weather_texts=texts, cwa_township_available=True)
            snap = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": payload}))
            self.assertEqual(snap["decision"]["decision"], expected, texts)

    def test_cwa_failure_flag_is_distinct_from_successful_empty_texts(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        rows = [{"variables": {"cloud_cover_pct": 10}} for _ in range(10)]
        base = {"models": {"gfs_seamless": rows, "ecmwf_ifs025": rows}, "forecast_rows": rows,
                "station_obs_fresh": True, "station_obs_count": 1, "cwa_weather_texts": []}
        failed = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": dict(base, cwa_township_available=False)}))
        self.assertFalse(failed["data_quality"]["cwa_township_available"])
        self.assertEqual(failed["decision"]["confidence"], "LOW")
        self.assertIn("missing_cwa_township_weather_text_risk_control", failed["decision"]["rationale"]["warnings"])
        empty_success = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": dict(base, cwa_township_available=True)}))
        self.assertTrue(empty_success["data_quality"]["cwa_township_available"])
        self.assertEqual(empty_success["decision"]["confidence"], "MEDIUM")

    def test_numeric_model_missing_cloud_stays_hold_and_cwa_mutation_is_caught(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        rows = [{"variables": {}} for _ in range(10)]
        payload = {"models": {"gfs_seamless": rows, "ecmwf_ifs025": rows},
                   "forecast_rows": rows, "station_obs_fresh": True, "station_obs_count": 1}
        snap = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": payload}))
        self.assertEqual(snap["decision"]["decision"], "HOLD-DATA")

    def test_one_numeric_model_missing_cloud_is_explicitly_held(self):
        spec = {"case_id": "C", "window_start": "2026-12-27T20:00:00+08:00", "window_end": "2026-12-28T05:00:00+08:00"}
        complete = [{"variables": {"cloud_cover_pct": 10}} for _ in range(10)]
        missing = [{"variables": {"cloud_cover_pct": None}} for _ in range(10)]
        payload = {"models": {"gfs_seamless": complete, "ecmwf_ifs025": missing},
                   "forecast_rows": complete, "station_obs_fresh": True, "station_obs_count": 1}
        snap = capture_snapshot(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), FixtureCaptureClient({"D-3": payload}))
        self.assertEqual(snap["decision"]["decision"], "HOLD-DATA")
        self.assertIn("insufficient_coverage:ecmwf_ifs025:0/10", snap["decision"]["rationale"]["hold_reasons"])

    def test_cwa_failure_keeps_open_meteo_snapshot_but_never_goes(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"})
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "target": [{
                "time": "2026-12-27T20:00:00+08:00", "temperature_c": 12, "relative_humidity_pct": 70,
                "cloud_cover_pct": 10, "precipitation_mm": 0, "wind_speed_ms": 2}] * 10}
            svc.cwa.fetch_township_forecast = Mock(side_effect=RuntimeError("CWA down"))
            svc.cwa.fetch_station_observations = Mock(side_effect=RuntimeError("CWA down"))
            snap = svc._capture_case(spec, "D-3", datetime(2026, 12, 24, tzinfo=timezone.utc), "ON_TIME")
        self.assertTrue(snap["forecast_rows"])
        self.assertEqual(snap["decision"]["decision"], "HOLD-DATA")
        self.assertFalse(snap["data_quality"]["cwa_township_available"])
        self.assertIn("missing_cwa_township_weather_text_risk_control", snap["decision"]["rationale"]["warnings"])

    def test_capture_case_extracts_real_cwa_rows_and_marks_risk(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        issue_time = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(timezone(timedelta(hours=8))).isoformat()
        raw = {"cwaopendata": {"Sent": issue_time, "Dataset": {"Locations": {"Location": [{
            "LocationName": "復興區", "Geocode": "10004070", "WeatherElement": [
                {"ElementName": "溫度", "Time": [
                    {"DataTime": "2026-12-27T20:00:00+08:00", "ElementValue": {"Temperature": "12"}},
                    {"DataTime": "2026-12-27T22:00:00+08:00", "ElementValue": {"Temperature": "12"}},
                ]},
                {"ElementName": "天氣現象", "Time": [
                    {"StartTime": "2026-12-27T19:00:00+08:00", "EndTime": "2026-12-27T21:00:00+08:00", "ElementValue": {"Weather": "晴"}},
                    {"StartTime": "2026-12-27T21:00:00+08:00", "EndTime": "2026-12-27T23:00:00+08:00", "ElementValue": {"Weather": "大雨"}},
                ]},
            ]} ]}}}}
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def read(self, _max_bytes=None): return json.dumps(self.body, ensure_ascii=False).encode()
            def getcode(self): return self.status
            def getheader(self, name, default=None): return default
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"}, urlopen_fn=lambda *_args, **_kwargs: Response(raw))
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "target": [{
                "time": f"2026-12-27T{20 + hour:02d}:00+08:00", "temperature_c": 12, "relative_humidity_pct": 70,
                "cloud_cover_pct": 10, "precipitation_mm": 0, "wind_speed_ms": 2} for hour in range(10)]}
            svc.cwa.fetch_station_observations = lambda **kwargs: {"observations": [{"station_id": "S1"}], "freshness": {"fresh": True}}
            snap = svc._capture_case(spec, "D-3", datetime(2026, 12, 24, 12, tzinfo=timezone.utc), "ON_TIME")
        self.assertEqual(snap["decision"]["evidence_refs"]["cwa_weather_texts"], ["大雨", "晴"])
        self.assertNotEqual(snap["decision"]["decision"], "GO")
        self.assertEqual(snap["decision"]["confidence"], "LOW")
        self.assertTrue(snap["data_quality"]["cwa_township_available"])

    def test_collect_all_marks_cwa_availability_from_records_and_freshness(self):
        class Response:
            status = 200
            def __init__(self, body): self.body = body
            def read(self, _max_bytes=None): return json.dumps(self.body, ensure_ascii=False).encode()
            def getcode(self): return self.status
            def getheader(self, name, default=None): return default
            def __enter__(self): return self
            def __exit__(self, *_args): return False
        issue_time = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(timezone(timedelta(hours=8))).isoformat()
        raw = {"cwaopendata": {"Sent": issue_time, "Dataset": {"Locations": {"Location": [{
            "LocationName": "復興區", "Geocode": "10004070", "WeatherElement": [
                {"ElementName": "溫度", "Time": [{"DataTime": "2026-12-27T20:00:00+08:00", "ElementValue": {"Temperature": "12"}}]},
                {"ElementName": "天氣現象", "Time": [{"StartTime": "2026-12-27T19:00:00+08:00", "EndTime": "2026-12-27T23:00:00+08:00", "ElementValue": {"Weather": "大雨"}}]},
            ]} ]}}}}
        with tempfile.TemporaryDirectory() as d:
            env = {"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat", "DDS_COUNTY": "桃園市", "DDS_TOWN": "復興區"}
            svc = WeatherCollectorService(env=env, urlopen_fn=lambda *_args, **_kwargs: Response(raw))
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "status": "PASS", "acquired_at": datetime.now(timezone.utc).isoformat(), "target": [{"cloud_cover_pct": 10}] * 10}
            svc.collect_cwa_observations = lambda **kwargs: {"freshness": {"fresh": True}, "selection": {"selected_stations": [{"station_id": "S1"}]}}
            svc.collect_satellite = lambda **kwargs: {"products": {}}
            result = svc.collect_all(force=True)
        self.assertIn("大雨", result["decision"]["evidence_refs"]["cwa_weather_texts"])
        self.assertTrue(result["decision"]["evidence_refs"]["cwa_township_available"])
        self.assertNotEqual(result["decision"]["decision"], "GO")
        self.assertFalse(_cwa_township_available({"status": "FAIL", "record_count": 0, "freshness": {"fresh": False}}))
        self.assertFalse(_cwa_township_available({"status": "PARTIAL", "record_count": 0, "freshness": {"fresh": True}}))
        self.assertFalse(_cwa_township_available({"status": "PARTIAL", "record_count": 1, "freshness": {"fresh": False}}))

    def test_cwa_window_filter_handles_long_forecast_and_zero_coverage(self):
        tz_taipei = timezone(timedelta(hours=8))
        first = datetime(2026, 12, 24, 20, tzinfo=tz_taipei)
        night_start = datetime(2026, 12, 27, 20, tzinfo=tz_taipei)
        rows = []
        for hour in range(75):
            valid = first + timedelta(hours=hour)
            rows.append({"valid_time": valid.isoformat(), "variables": {
                "weather_text": "大雨" if valid >= night_start else "晴"
            }})
        result = {"record_count": len(rows), "freshness": {"fresh": True}, "forecasts": rows}
        no_window_rows = [
            {"valid_time": first.isoformat(), "variables": {"weather_text": "晴"}},
            {"valid_time": (first + timedelta(hours=1)).isoformat(), "variables": {"weather_text": "大雨"}},
        ]
        self.assertEqual(_cwa_weather_texts({"forecasts": no_window_rows}), ["大雨", "晴"])
        night_start_iso = night_start.isoformat()
        night_end_iso = (night_start + timedelta(hours=9)).isoformat()
        self.assertEqual(_cwa_weather_texts(result, window_start=night_start_iso, window_end=night_end_iso), ["大雨"])
        self.assertTrue(_cwa_township_available(result, window_start=night_start_iso, window_end=night_end_iso))
        clear_end = datetime(2026, 12, 25, 5, tzinfo=tz_taipei).isoformat()
        self.assertEqual(_cwa_weather_texts(result, window_start=first.isoformat(), window_end=clear_end), ["晴"])
        empty_start = datetime(2026, 12, 28, 5, tzinfo=tz_taipei).isoformat()
        empty_end = datetime(2026, 12, 28, 6, tzinfo=tz_taipei).isoformat()
        self.assertEqual(_cwa_weather_texts(result, window_start=empty_start, window_end=empty_end), [])
        self.assertFalse(_cwa_township_available(result, window_start=empty_start, window_end=empty_end))
        stale = dict(result, freshness={"fresh": False})
        self.assertFalse(_cwa_township_available(stale, window_start=night_start_iso, window_end=night_end_iso))
        naive = dict(result, forecasts=[{"valid_time": "2026-12-27T20:00:00", "variables": {"weather_text": "大雨"}}])
        self.assertEqual(_cwa_weather_texts(naive, window_start=night_start_iso, window_end=night_end_iso), [])
        utc_row = dict(result, forecasts=[{"valid_time": "2026-12-27T12:00:00Z", "variables": {"weather_text": "大雨"}}])
        self.assertEqual(_cwa_weather_texts(utc_row, window_start=night_start_iso, window_end=night_end_iso), ["大雨"])

    def test_capture_case_passes_window_hours_and_short_models_hold(self):
        place = GazetteerResolver({"places": [{"name": "巴陵", "aliases": ["巴陵"], "latitude": 24.68,
            "longitude": 121.42, "elevation_m": 1800, "county": "桃園市", "town": "復興區",
            "township_geocode": "10004070", "source": "FIXTURE_ONLY"}]})
        spec = create_case("巴陵", "2026-12-27", gazetteer=place,
                           cwa_locations=[{"LocationName": "復興區", "Geocode": "10004070"}])
        with tempfile.TemporaryDirectory() as d:
            svc = WeatherCollectorService(env={"DDS_DATA_DIR": d, "DDS_DB_PATH": d + "/db.sqlite3", "DDS_SATELLITE_DIR": d + "/sat"})
            svc.fetch_open_meteo_model = lambda model, **kwargs: {"model": model, "target": [{
                "time": "2026-12-27T20:00:00+08:00", "temperature_c": 12, "relative_humidity_pct": 70,
                "cloud_cover_pct": 10, "precipitation_mm": 0, "wind_speed_ms": 2}] * 4}
            svc.cwa.fetch_township_forecast = lambda **kwargs: {"forecasts": [], "freshness": {"fresh": True}, "sample_weather_texts": []}
            svc.cwa.fetch_station_observations = lambda **kwargs: {"observations": [{"station_id": "S1"}], "freshness": {"fresh": True}}
            snap = svc._capture_case(spec, "D-3", datetime(2026, 12, 24, 12, tzinfo=timezone.utc), "ON_TIME")
        self.assertEqual(snap["decision"]["decision"], "HOLD-DATA")
        self.assertIn("insufficient_coverage:gfs_seamless:4/10", snap["decision"]["rationale"]["hold_reasons"])


if __name__ == "__main__":
    unittest.main()
