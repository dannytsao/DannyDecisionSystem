"""End-to-end HTTP server & restart-persistence test for WP-04 and WP-06."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import WeatherCollectorService, create_server
from config import load_config
from tests.test_cwa_and_stations import SAMPLE_O_A0001
from tests.test_satellite import _make_valid_png


def _make_open_meteo_payload() -> dict:
    times = [
        "2026-12-14T20:00", "2026-12-14T21:00", "2026-12-14T22:00", "2026-12-14T23:00",
        "2026-12-15T00:00", "2026-12-15T01:00", "2026-12-15T02:00", "2026-12-15T03:00",
        "2026-12-15T04:00", "2026-12-15T05:00",
    ]
    n = len(times)
    return {
        "elevation": 750.0,
        "hourly_units": {"temperature_2m": "°C", "cloud_cover": "%"},
        "hourly": {
            "time": times,
            "temperature_2m": [14.0] * n,
            "dew_point_2m": [11.0] * n,
            "relative_humidity_2m": [82.0] * n,
            "cloud_cover": [20.0] * n,
            "cloud_cover_low": [10.0] * n,
            "cloud_cover_mid": [5.0] * n,
            "cloud_cover_high": [5.0] * n,
            "precipitation": [0.0] * n,
            "wind_speed_10m": [2.0] * n,
            "wind_direction_10m": [45.0] * n,
            "wind_gusts_10m": [4.0] * n,
        },
    }


def _make_fake_upstream():
    now_iso = datetime.now(timezone.utc).isoformat()
    png_bytes = _make_valid_png(800, 800)
    sat_meta = {
        "cwaopendata": {
            "sent": now_iso,
            "dataset": {
                "GeoInfo": {"LongitudeRange": "116-126", "LatitudeRange": "19-28"},
                "ObsTime": {"Datetime": now_iso},
                "Resource": {
                    "ResourceDesc": "台灣紅外線彩色衛星雲圖",
                    "ProductURL": "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0028-003.jpg",
                },
            },
        }
    }
    town_fcst = {
        "cwaopendata": {
            "Sent": now_iso,
            "Dataset": {
                "Locations": {
                    "Location": [
                        {
                            "LocationName": "大湖鄉",
                            "Geocode": "10005080",
                            "WeatherElement": [
                                {
                                    "ElementName": "溫度",
                                    "Time": [{"DataTime": "2026-12-15T06:00:00+08:00", "ElementValue": {"Temperature": "12"}}],
                                },
                                {
                                    "ElementName": "天氣現象",
                                    "Time": [
                                        {
                                            "StartTime": "2026-12-15T06:00:00+08:00",
                                            "EndTime": "2026-12-15T09:00:00+08:00",
                                            "ElementValue": {"Weather": "晴", "WeatherCode": "01"},
                                        }
                                    ],
                                },
                            ],
                        }
                    ]
                }
            },
        }
    }
    om_payload = _make_open_meteo_payload()
    obs_payload = json.loads(json.dumps(SAMPLE_O_A0001))
    obs_payload["cwaopendata"]["sent"] = now_iso

    class FakeResp:
        status = 200
        headers = {"Content-Type": "application/json", "Last-Modified": "Tue, 15 Dec 2026 02:18:22 GMT"}

        def __init__(self, url: str, body: bytes) -> None:
            self.url = url
            self._body = body

        def read(self, _n: int = -1) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, timeout=20):
        u = req.full_url
        if "api.open-meteo.com" in u:
            return FakeResp(u, json.dumps(om_payload).encode("utf-8"))
        if "O-A0001-001" in u:
            return FakeResp(u, json.dumps(obs_payload).encode("utf-8"))
        if "F-D0047-013.json" in u:
            return FakeResp(u, json.dumps(town_fcst).encode("utf-8"))
        if u.endswith(".json"):
            return FakeResp(u, json.dumps(sat_meta).encode("utf-8"))
        return FakeResp(u, png_bytes)

    return fake_open


class HttpAndRestartPersistenceTests(unittest.TestCase):
    def test_persistence_across_server_restart_and_deduplication(self) -> None:
        fake_open = _make_fake_upstream()
        with tempfile.TemporaryDirectory() as td:
            env = {
                "DDS_DATA_DIR": td,
                "DDS_DB_PATH": str(Path(td) / "collector.sqlite3"),
                "DDS_SATELLITE_DIR": str(Path(td) / "sat"),
                "CWA_API_KEY": "fixture-key-123456",
            }

            # --- Instance 1: Start, collect via HTTP, verify endpoints, then shut down ---
            svc1 = WeatherCollectorService(load_config(env=env), env=env, urlopen_fn=fake_open)
            srv1 = create_server(svc1, host="127.0.0.1", port=0)
            port1 = srv1.server_address[1]
            t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
            t1.start()
            try:
                with urlopen(f"http://127.0.0.1:{port1}/forecast", timeout=10) as r:
                    d1 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(d1["schema"], "dds.weather.collector.v2")
                self.assertGreater(d1["storage_counts"]["forecasts"], 0)
                self.assertGreater(d1["storage_counts"]["observations"], 0)
                self.assertGreater(d1["storage_counts"]["satellite_evidence"], 0)
                self.assertEqual(d1["storage_counts"]["decisions"], 1)

                with urlopen(f"http://127.0.0.1:{port1}/image/cwa", timeout=10) as r:
                    img = r.read()
                self.assertTrue(img.startswith(b"\x89PNG"))

                with urlopen(f"http://127.0.0.1:{port1}/metrics/reliability", timeout=10) as r:
                    rel1 = json.loads(r.read().decode("utf-8"))
                self.assertGreater(rel1["reliability"]["total_runs"], 0)
            finally:
                srv1.shutdown()
                srv1.server_close()

            counts_after_run1 = dict(d1["storage_counts"])

            # --- Instance 2: Brand-new service & server (simulating process restart) ---
            svc2 = WeatherCollectorService(load_config(env=env), env=env, urlopen_fn=fake_open)
            srv2 = create_server(svc2, host="127.0.0.1", port=0)
            port2 = srv2.server_address[1]
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()
            try:
                # Immediately verify data survived restart BEFORE any new collection
                with urlopen(f"http://127.0.0.1:{port2}/health", timeout=10) as r:
                    h2 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(h2["storage_counts"]["forecasts"], counts_after_run1["forecasts"])
                self.assertEqual(h2["storage_counts"]["observations"], counts_after_run1["observations"])
                self.assertEqual(h2["storage_counts"]["satellite_evidence"], counts_after_run1["satellite_evidence"])
                self.assertEqual(h2["storage_counts"]["decisions"], counts_after_run1["decisions"])

                # Trigger second collection with identical upstream payloads -> deduplication prevents duplicates
                with urlopen(f"http://127.0.0.1:{port2}/forecast", timeout=10) as r:
                    d2 = json.loads(r.read().decode("utf-8"))
                self.assertEqual(d2["storage_counts"]["observations"], counts_after_run1["observations"])
                self.assertEqual(d2["storage_counts"]["forecasts"], counts_after_run1["forecasts"])
                self.assertEqual(d2["storage_counts"]["satellite_evidence"], counts_after_run1["satellite_evidence"])

                # Verify backtest endpoint works across restart
                with urlopen(f"http://127.0.0.1:{port2}/backtest", timeout=10) as r:
                    bt = json.loads(r.read().decode("utf-8"))
                self.assertEqual(bt["schema"], "dds.weather.backtest.v1")
                self.assertEqual(bt["case_id"], "DDS-ASTRO-BT-0001")
            finally:
                srv2.shutdown()
                srv2.server_close()


if __name__ == "__main__":
    unittest.main()
