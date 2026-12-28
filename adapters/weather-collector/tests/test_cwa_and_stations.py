"""Tests for WP-01 CWA client and WP-02 representative station selection."""

from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import load_config
from cwa import CWAClient, parse_station_observations, parse_township_forecast
from stations import select_representative_stations


SAMPLE_O_A0001 = {
    "cwaopendata": {
        "sent": "2026-12-15T10:18:05+08:00",
        "dataset": {
            "Station": [
                {
                    "StationId": "C0E610",
                    "StationName": "馬都安",
                    "ObsTime": {"DateTime": "2026-12-15T10:00:00+08:00"},
                    "GeoInfo": {
                        "CountyName": "苗栗縣",
                        "TownName": "泰安鄉",
                        "StationAltitude": "850.0",
                        "Coordinates": [
                            {"CoordinateName": "WGS84", "StationLatitude": "24.451272", "StationLongitude": "120.930192"}
                        ],
                    },
                    "WeatherElement": {
                        "Weather": "晴",
                        "AirTemperature": "15.4",
                        "RelativeHumidity": "99",
                        "WindSpeed": "0.0",
                        "WindDirection": "0.0",
                        "AirPressure": "926.4",
                        "Now": {"Precipitation": "0.0"},
                        "GustInfo": {"PeakGustSpeed": "-99"},
                    },
                },
                {
                    "StationId": "K2E710",
                    "StationName": "苗改生物防治研究中心",
                    "ObsTime": {"DateTime": "2026-12-15T10:00:00+08:00"},
                    "GeoInfo": {
                        "CountyName": "苗栗縣",
                        "TownName": "大湖鄉",
                        "StationAltitude": "286.0",
                        "Coordinates": [
                            {"CoordinateName": "WGS84", "StationLatitude": "24.422861", "StationLongitude": "120.871833"}
                        ],
                    },
                    "WeatherElement": {
                        "Weather": "晴",
                        "AirTemperature": "19.2",
                        "RelativeHumidity": "68",
                        "WindSpeed": "2.0",
                        "WindDirection": "35.0",
                        "AirPressure": "988.6",
                        "Now": {"Precipitation": "0.0"},
                    },
                },
                {
                    "StationId": "C2FA00",
                    "StationName": "烏石坑",
                    "ObsTime": {"DateTime": "2026-12-15T10:00:00+08:00"},
                    "GeoInfo": {
                        "CountyName": "臺中市",
                        "TownName": "和平區",
                        "StationAltitude": "983.0",
                        "Coordinates": [
                            {"CoordinateName": "WGS84", "StationLatitude": "24.273503", "StationLongitude": "120.947617"}
                        ],
                    },
                    "WeatherElement": {
                        "Weather": "晴",
                        "AirTemperature": "-99",
                        "RelativeHumidity": "-99",
                        "WindSpeed": "-99",
                        "AirPressure": "-99",
                    },
                },
            ]
        },
    }
}


class CWAAndStationTests(unittest.TestCase):
    def test_missing_key_probe_and_s3_fallback(self) -> None:
        calls = []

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
            calls.append(req.full_url)
            return FakeResp(req.full_url, json.dumps(SAMPLE_O_A0001).encode("utf-8"))

        client = CWAClient(env={}, urlopen_fn=fake_open)
        probe = client.probe_rest_credential()
        self.assertEqual(probe["rest_status"], "MISSING_CREDENTIAL")
        self.assertFalse(probe["cwa_api_key_present"])

        with self.assertRaisesRegex(RuntimeError, "CWA_API_KEY or CWA_AUTHORIZATION"):
            client.fetch_station_observations(dataset_id="O-A0001-001")
        self.assertEqual(calls, [])

    def test_station_observations_with_fixture_key_use_authenticated_dataset(self) -> None:
        calls = []
        class FakeResp:
            status = 200
            headers = {"Content-Type": "application/json"}
            def read(self, _n: int = -1) -> bytes:
                return json.dumps(SAMPLE_O_A0001).encode("utf-8")
            def __enter__(self): return self
            def __exit__(self, *args): return False
        def fake_open(req, timeout=20):
            calls.append(req.full_url)
            return FakeResp()
        client = CWAClient(env={"CWA_API_KEY": "fixture-key-123456"}, urlopen_fn=fake_open)
        obs = client.fetch_station_observations(dataset_id="O-A0001-001")
        self.assertEqual(obs["station_count"], 3)
        self.assertFalse(obs["meta"]["fallback_used"])
        self.assertTrue(calls[0].startswith("https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001"))

    def test_rest_401_redacts_key_and_falls_back_to_s3(self) -> None:
        secret = "CWA-FAKE-TEST-SECRET-999999"

        class FakeResp:
            status = 200
            headers = {"Content-Type": "application/json"}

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
            if "opendata.cwa.gov.tw" in req.full_url:
                raise HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
            return FakeResp(req.full_url, json.dumps(SAMPLE_O_A0001).encode("utf-8"))

        client = CWAClient(env={"CWA_API_KEY": secret}, urlopen_fn=fake_open)
        probe = client.probe_rest_credential()
        self.assertEqual(probe["rest_status"], "INVALID_OR_UNREACHABLE")
        self.assertNotIn(secret, json.dumps(probe))

        raw, meta = client.fetch_dataset_json("O-A0001-001")
        self.assertTrue(meta["fallback_used"])
        self.assertNotIn(secret, json.dumps(meta))
        self.assertIn("cwaopendata", raw)

    def test_station_selection_excludes_sentinel_offline_and_ranks_elevation(self) -> None:
        _, obs = parse_station_observations(
            SAMPLE_O_A0001,
            dataset_id="O-A0001-001",
            acquired_at="2026-12-15T02:20:00+00:00",
            payload_sha256="abc",
            source_meta={"auth_mode": "test", "url": "https://example.com"},
            case_id="DDS-ASTRO-BT-0001",
        )
        cfg = load_config(env={})
        sel = select_representative_stations(cfg.target, obs, max_distance_km=20.0)
        selected_ids = [s["station_id"] for s in sel["selected_stations"]]
        self.assertEqual(selected_ids[0], "C0E610")  # Best elevation match (+100m vs 286m valley)
        self.assertIn("K2E710", selected_ids)
        self.assertNotIn("C2FA00", selected_ids)  # All -99 sensors -> offline excluded
        excluded_ids = [s["station_id"] for s in sel["excluded_sensor_offline_nearby"]]
        self.assertIn("C2FA00", excluded_ids)

    def test_township_forecast_parser(self) -> None:
        sample = {
            "cwaopendata": {
                "Sent": "2026-12-15T06:14:01+08:00",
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
        issue, rows = parse_township_forecast(
            sample,
            dataset_id="F-D0047-013",
            town_name="大湖鄉",
            acquired_at="2026-12-15T02:20:00+00:00",
            payload_sha256="deadbeef",
            source_meta={"auth_mode": "test", "url": "https://example.com"},
            case_id="DDS-ASTRO-BT-0001",
        )
        self.assertEqual(issue, "2026-12-15T06:14:01+08:00")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["variables"]["temperature_c"], 12.0)
        self.assertEqual(rows[0]["variables"]["weather_text"], "晴")


if __name__ == "__main__":
    unittest.main()
