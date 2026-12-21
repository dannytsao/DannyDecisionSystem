"""Tests for WP-05 official satellite acquisition, preservation, and quality validation."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from satellite import acquire_cwa_satellite, validate_image_quality


def _make_valid_png(width: int = 400, height: int = 400) -> bytes:
    """Create a valid non-blank PNG using pure Python stdlib (no Pillow required)."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        c = ctype + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # Build varied pixel rows so entropy / stddev check passes
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.extend(((x * 7 + y * 3) % 256, (x * 11 + y * 5) % 256, (x * 13 + y * 17) % 256))
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class SatelliteTests(unittest.TestCase):
    def test_quality_validation_accepts_valid_and_rejects_corrupt(self) -> None:
        good_png = _make_valid_png(400, 400)
        res = validate_image_quality(good_png, min_dimension=300)
        self.assertTrue(res["valid"])
        self.assertEqual(res["format"], "PNG")
        self.assertEqual(res["dimensions"], [400, 400])

        tiny = validate_image_quality(b"not an image", min_dimension=300)
        self.assertFalse(tiny["valid"])

        small_png = _make_valid_png(64, 64)
        too_small = validate_image_quality(small_png, min_dimension=300)
        self.assertFalse(too_small["valid"])

    def test_acquire_preserves_bytes_and_separates_inference(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        good_png = _make_valid_png(400, 400)
        meta_doc = {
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

        class FakeResp:
            status = 200
            headers = {"Content-Type": "image/png", "Last-Modified": "Tue, 15 Dec 2026 02:15:48 GMT"}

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
            if req.full_url.endswith(".json"):
                return FakeResp(req.full_url, json.dumps(meta_doc).encode("utf-8"))
            return FakeResp(req.full_url, good_png)

        with tempfile.TemporaryDirectory() as td:
            rec, raw = acquire_cwa_satellite("O-B0028-003", save_dir=Path(td), urlopen_fn=fake_open)
            self.assertEqual(rec["status"], "PASS")
            self.assertEqual(rec["obs_time"], now_iso)
            self.assertIsNotNone(raw)
            self.assertTrue(Path(rec["artifact_path"]).is_file())
            self.assertEqual(rec["inference"]["kind"], "UNVERIFIED_INFERENCE")
            self.assertTrue(rec["inference"]["requires_human_or_calibrated_visual_review"])


if __name__ == "__main__":
    unittest.main()
