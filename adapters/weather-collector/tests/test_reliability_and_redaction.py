"""Tests for WP-06 reliability primitives: redaction, sentinels, freshness, retries, schema validation."""

from __future__ import annotations

import io
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from reliability import (
    CooldownTracker,
    check_freshness,
    fetch_with_retry,
    normalize_cwa_numeric,
    redact_secrets,
    sanitize_url,
    validate_forecast_schema,
    validate_observation_schema,
)


class ReliabilityTests(unittest.TestCase):
    def test_sanitize_url_and_redact_secrets(self) -> None:
        secret = "CWA-1234ABCD-5678-90EF-GHIJ-KLMNOPQRSTUV"
        url = f"https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001?Authorization={secret}&limit=1"
        safe_url = sanitize_url(url)
        self.assertNotIn(secret, safe_url)
        self.assertIn("REDACTED", safe_url)
        self.assertIn("limit=1", safe_url)

        err_text = f"HTTP 401 failed with Authorization={secret} and Bearer SuperSecretToken99"
        redacted = redact_secrets(err_text, extra_secrets=[secret])
        self.assertNotIn(secret, redacted)
        self.assertNotIn("SuperSecretToken99", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_cwa_sentinel_normalization(self) -> None:
        for sentinel in ("-99", "-99.0", -99, -998, -999, "X", "&", "", None):
            self.assertIsNone(normalize_cwa_numeric(sentinel))
        self.assertEqual(normalize_cwa_numeric("T"), 0.0)
        self.assertEqual(normalize_cwa_numeric("19.2"), 19.2)
        self.assertEqual(normalize_cwa_numeric("-2.5"), -2.5)

    def test_freshness_bounds(self) -> None:
        now = datetime(2026, 12, 15, 2, 30, 0, tzinfo=timezone.utc)
        ok = check_freshness("2026-12-15T10:15:00+08:00", max_age_seconds=3600, now_utc=now)
        self.assertTrue(ok["fresh"])
        self.assertEqual(ok["age_seconds"], 900.0)

        stale = check_freshness("2026-12-15T08:00:00+08:00", max_age_seconds=3600, now_utc=now)
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["reason"], "stale_beyond_threshold")

        future = check_freshness("2026-12-15T12:00:00+08:00", max_age_seconds=3600, now_utc=now)
        self.assertFalse(future["fresh"])
        self.assertEqual(future["reason"], "timestamp_in_future")

    def test_retry_and_429_cooldown(self) -> None:
        calls = {"n": 0}

        class FakeResp:
            status = 200
            url = "https://example.com/ok"
            headers = {"Content-Type": "application/json"}

            def read(self, _n: int = -1) -> bytes:
                return b'{"ok":true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def flaky_open(req, timeout=10):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("transient timeout")
            return FakeResp()

        raw, meta = fetch_with_retry(
            "https://example.com/ok",
            max_retries=2,
            urlopen_fn=flaky_open,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(raw, b'{"ok":true}')
        self.assertEqual(meta["attempts"], 2)

        cooldown = CooldownTracker()

        def rate_limited_open(req, timeout=10):
            raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b""))

        with self.assertRaises(RuntimeError):
            fetch_with_retry(
                "https://example.com/rl",
                cooldown=cooldown,
                source_key="test:rl",
                urlopen_fn=rate_limited_open,
            )
        active, remaining = cooldown.is_cooling_down("test:rl")
        self.assertTrue(active)
        self.assertGreater(remaining, 0)

    def test_schema_validation_rejects_bad_ranges(self) -> None:
        bad_obs = {
            "source": "cwa",
            "dataset_id": "O-A0001-001",
            "station_id": "C0E610",
            "obs_time": "2026-12-15T10:00:00+08:00",
            "acquired_at": "2026-12-15T02:20:00+00:00",
            "data_status": "OBSERVED",
            "variables": {"temperature_c": 99.0, "relative_humidity_pct": 150.0},
        }
        ok, errs = validate_observation_schema(bad_obs)
        self.assertFalse(ok)
        self.assertIn("temperature_out_of_physical_range", errs)
        self.assertIn("humidity_out_of_physical_range", errs)

        bad_fcst = {
            "source": "open_meteo",
            "model": "gfs_seamless",
            "valid_time": "2026-12-15T00:00:00+08:00",
            "acquired_at": "2026-12-14T12:00:00+00:00",
            "variables": {"cloud_cover_pct": 120.0},
        }
        ok2, errs2 = validate_forecast_schema(bad_fcst)
        self.assertFalse(ok2)
        self.assertIn("cloud_cover_pct_out_of_range", errs2)


if __name__ == "__main__":
    unittest.main()
