"""Tests for WP-03 archive backfill and WP-04 append-only SQLite storage."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backfill import parse_cb0024_archive, probe_codis_availability, run_backfill
from cwa import CWAClient
from storage import AppendOnlyStore


SAMPLE_CB0024 = {
    "cwaopendata": {
        "sent": "2026-12-14T12:30:05+08:00",
        "resources": {
            "resource": {
                "data": {
                    "surfaceObs": {
                        "location": [
                            {
                                "station": {"StationID": "467280", "StationName": "後龍", "StationAltitude": "24"},
                                "stationObsTimes": {
                                    "stationObsTime": [
                                        {
                                            "DateTime": "2026-12-13T23:00:00+08:00",
                                            "weatherElements": {
                                                "AirTemperature": "16.5",
                                                "RelativeHumidity": "78",
                                                "WindSpeed": "3.1",
                                                "AirPressure": "1016.2",
                                                "Precipitation": "0.0",
                                            },
                                        },
                                        {
                                            "DateTime": "2026-12-14T00:00:00+08:00",
                                            "weatherElements": {
                                                "AirTemperature": "16.0",
                                                "RelativeHumidity": "80",
                                                "WindSpeed": "2.8",
                                                "AirPressure": "1016.5",
                                                "Precipitation": "0.0",
                                            },
                                        },
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        },
    }
}


class BackfillAndStorageTests(unittest.TestCase):
    def test_backfill_without_credential_fails_closed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "CWA_API_KEY or CWA_AUTHORIZATION"):
            run_backfill(
                CWAClient(env={}, urlopen_fn=lambda *_args, **_kwargs: self.fail("network called")),
                case_id="CASE", window_start_iso="2026-12-14T20:00:00+08:00",
                window_end_iso="2026-12-14T21:00:00+08:00", manned_station_ids=["467280"],
            )

    def test_backfill_marks_publication_delay_and_never_substitutes_forecasts(self) -> None:
        res = parse_cb0024_archive(
            SAMPLE_CB0024,
            dataset_id="C-B0024-001",
            station_ids=["467280"],
            window_start_iso="2026-12-14T20:00:00+08:00",
            window_end_iso="2026-12-15T05:00:00+08:00",
            acquired_at="2026-12-15T02:20:00+00:00",
            payload_sha256="abc",
            source_meta={"url": "https://example.com", "http_status": 200},
            case_id="DDS-ASTRO-BT-0001",
        )
        self.assertEqual(res["status"], "PARTIAL_PUBLICATION_DELAY")
        self.assertFalse(res["substituted_with_forecast"])
        self.assertEqual(res["observed_records"], 0)
        self.assertEqual(len(res["records"]), 10)
        self.assertTrue(all(r["data_status"] == "MISSING_PUBLICATION_DELAY" for r in res["records"]))

        # Published window (2026-12-13T23:00..2026-12-14T00:00) yields real OBSERVED rows
        res_ok = parse_cb0024_archive(
            SAMPLE_CB0024,
            dataset_id="C-B0024-001",
            station_ids=["467280"],
            window_start_iso="2026-12-13T23:00:00+08:00",
            window_end_iso="2026-12-14T00:00:00+08:00",
            acquired_at="2026-12-15T02:20:00+00:00",
            payload_sha256="abc",
            source_meta={"url": "https://example.com", "http_status": 200},
            case_id="VERIFY-1213",
        )
        self.assertEqual(res_ok["status"], "PASS")
        self.assertEqual(res_ok["observed_records"], 2)
        self.assertEqual(res_ok["records"][0]["station_alt_m"], 24.0)

    def test_codis_waf_detection(self) -> None:
        class FakeWafResp:
            status = 200
            url = "https://codis.cwa.gov.tw/api/station_data"
            headers = {"Content-Type": "text/html"}

            def read(self, _n: int = -1) -> bytes:
                return b"<html><title>Request Rejected</title>Your support ID is: 123</html>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        probe = probe_codis_availability(urlopen_fn=lambda req, timeout=15: FakeWafResp())
        self.assertEqual(probe["status"], "BLOCKED_BY_WAF")

    def test_append_only_immutability_and_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector.sqlite3"
            store = AppendOnlyStore(db)
            obs = {
                "case_id": "DDS-ASTRO-BT-0001",
                "source": "cwa_s3_opendata",
                "dataset_id": "O-A0001-001",
                "station_id": "C0E610",
                "station_name": "馬都安",
                "obs_time": "2026-12-15T10:00:00+08:00",
                "acquired_at": "2026-12-15T02:20:00+00:00",
                "data_status": "OBSERVED",
                "variables": {"temperature_c": 15.4},
                "payload_sha256": "sha1",
                "provenance": {"url": "https://example.com"},
            }
            ins1, h1 = store.append_observation(obs)
            ins2, h2 = store.append_observation(obs)
            self.assertTrue(ins1)
            self.assertFalse(ins2)
            self.assertEqual(h1, h2)
            self.assertEqual(store.table_counts()["observations"], 1)

            # Verify SQLite triggers block UPDATE and DELETE on append-only tables
            conn = sqlite3.connect(str(db))
            try:
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE observations SET station_name = 'TAMPERED'")
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("DELETE FROM observations")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
