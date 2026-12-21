"""WP-05: Permitted official satellite imagery acquisition, preservation, and quality validation.

Hard rules:
- Acquire official CWA OpenData satellite products (`O-B0028-003` Taiwan IR Color,
  `O-B0032-004` High-Res East Asia Enhanced IR) together with their official `.json` metadata.
- Preserve original raw image bytes on disk with SHA-256 and observation timestamp.
- Validate image format, dimensions, file integrity, non-blank entropy, and timestamp freshness.
- Explicitly separate verified `observation_metadata` from `visual_inference`
  (never fabricate cloud-cover percentages from raw image pixels).
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from reliability import CooldownTracker, check_freshness, fetch_with_retry, utc_now_iso

try:
    from PIL import Image, ImageStat  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback path
    Image = None
    ImageStat = None


CWA_SATELLITE_PRODUCTS: Dict[str, Dict[str, Any]] = {
    "O-B0028-003": {
        "name": "taiwan_ir_color",
        "meta_url": "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0028-003.json",
        "image_url": "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0028-003.jpg",
        "min_dimension": 300,
        "max_age_seconds": 3600,
    },
    "O-B0032-004": {
        "name": "east_asia_hi_res_enhanced_ir",
        "meta_url": "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0032-004.json",
        "image_url": "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/Observation/O-B0032-004.jpg",
        "min_dimension": 800,
        "max_age_seconds": 3600,
    },
}


def _parse_image_header_stdlib(raw: bytes) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
    """Pure-stdlib JPEG/PNG magic-byte and dimension parser for environments without Pillow."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        w, h = struct.unpack(">II", raw[16:24])
        return "PNG", (w, h)
    if raw.startswith(b"\xff\xd8"):
        i = 2
        while i < len(raw) - 8:
            while i < len(raw) and raw[i] == 0xFF:
                i += 1
            if i >= len(raw):
                break
            marker = raw[i]
            i += 1
            if marker in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", raw[i + 3 : i + 7])
                return "JPEG", (w, h)
            if marker in (0xD8, 0xD9):
                continue
            if i + 2 > len(raw):
                break
            seg_len = struct.unpack(">H", raw[i : i + 2])[0]
            if seg_len < 2:
                break
            i += seg_len
        return "JPEG", None
    return None, None


def validate_image_quality(raw: bytes, *, min_dimension: int = 200) -> Dict[str, Any]:
    """Validate image bytes: format, dimensions, structural integrity, and non-blank complexity."""
    if not raw or len(raw) < 1024:
        return {"valid": False, "reason": "image_too_small", "byte_size": len(raw)}

    fmt: Optional[str] = None
    dims: Optional[Tuple[int, int]] = None
    pixel_stddev: Optional[float] = None
    decoder = "stdlib"

    if Image is not None:
        decoder = "pillow"
        try:
            with Image.open(io.BytesIO(raw)) as im:
                fmt = im.format
                dims = im.size
                im.verify()
            with Image.open(io.BytesIO(raw)) as im2:
                rgb = im2.convert("RGB")
                stat = ImageStat.Stat(rgb)
                pixel_stddev = round(sum(stat.stddev) / len(stat.stddev), 2)
        except Exception as exc:
            return {"valid": False, "reason": f"pillow_decode_failed:{exc}", "byte_size": len(raw)}
    else:
        fmt, dims = _parse_image_header_stdlib(raw)
        if fmt == "JPEG" and not raw.rstrip().endswith(b"\xff\xd9"):
            return {"valid": False, "reason": "truncated_jpeg_missing_eoi", "byte_size": len(raw)}

    if fmt not in ("JPEG", "PNG") or dims is None:
        return {"valid": False, "reason": "unsupported_or_corrupt_image", "format": fmt, "dimensions": dims}

    if min(dims) < min_dimension:
        return {
            "valid": False,
            "reason": f"dimensions_below_minimum:{dims}<{min_dimension}",
            "format": fmt,
            "dimensions": list(dims),
        }

    # Non-blank check: Pillow pixel stddev when available, plus compressed-entropy ratio fallback
    comp_ratio = round(len(zlib.compress(raw[:32768], level=6)) / min(len(raw), 32768), 3)
    if pixel_stddev is not None and pixel_stddev < 2.0:
        return {
            "valid": False,
            "reason": "blank_or_uniform_image",
            "format": fmt,
            "dimensions": list(dims),
            "pixel_stddev": pixel_stddev,
        }
    if pixel_stddev is None and comp_ratio < 0.05:
        return {
            "valid": False,
            "reason": "low_entropy_possible_blank_image",
            "format": fmt,
            "dimensions": list(dims),
            "compression_ratio": comp_ratio,
        }

    return {
        "valid": True,
        "reason": "ok",
        "decoder": decoder,
        "format": fmt,
        "dimensions": list(dims),
        "byte_size": len(raw),
        "pixel_stddev": pixel_stddev,
        "compression_ratio": comp_ratio,
    }


def acquire_cwa_satellite(
    dataset_id: str,
    *,
    save_dir: Optional[Path] = None,
    cooldown: Optional[CooldownTracker] = None,
    urlopen_fn: Optional[Callable[..., Any]] = None,
) -> Tuple[Dict[str, Any], Optional[bytes]]:
    """Acquire official CWA satellite metadata + original image bytes, preserving raw artifact on disk."""
    spec = CWA_SATELLITE_PRODUCTS.get(dataset_id)
    if spec is None:
        raise ValueError(f"Unsupported satellite dataset_id: {dataset_id}")

    acquired_at = utc_now_iso()
    obs_time: Optional[str] = None
    issue_time: Optional[str] = None
    product_desc: Optional[str] = None
    geo_info: Dict[str, Any] = {}
    image_url = spec["image_url"]
    meta_error: Optional[str] = None

    # Step 1: Fetch official companion JSON metadata for authoritative ObsTime & GeoInfo
    try:
        meta_bytes, meta_http = fetch_with_retry(
            spec["meta_url"],
            timeout=15,
            max_retries=2,
            cooldown=cooldown,
            source_key=f"cwa_sat_meta:{dataset_id}",
            urlopen_fn=urlopen_fn,
        )
        meta_doc = json.loads(meta_bytes.decode("utf-8"))
        cwa = meta_doc.get("cwaopendata") or {}
        issue_time = cwa.get("sent")
        ds = cwa.get("dataset") or {}
        obs_time = (ds.get("ObsTime") or {}).get("Datetime")
        geo_info = ds.get("GeoInfo") or {}
        res = ds.get("Resource") or {}
        product_desc = res.get("ResourceDesc")
        if res.get("ProductURL"):
            image_url = res["ProductURL"]
    except Exception as exc:
        meta_error = str(exc)

    # Step 2: Fetch original image bytes
    try:
        img_bytes, img_http = fetch_with_retry(
            image_url,
            timeout=20,
            max_retries=2,
            max_bytes=12_000_000,
            cooldown=cooldown,
            source_key=f"cwa_sat_img:{dataset_id}",
            urlopen_fn=urlopen_fn,
        )
    except Exception as exc:
        return (
            {
                "source": "cwa_s3_satellite",
                "dataset_id": dataset_id,
                "product_desc": product_desc,
                "obs_time": obs_time,
                "issue_time": issue_time,
                "acquired_at": acquired_at,
                "status": "FAIL",
                "error": str(exc),
                "meta_error": meta_error,
                "quality": {"valid": False, "reason": "fetch_failed"},
                "inference": {
                    "kind": "UNVERIFIED_INFERENCE",
                    "cloud_assessment": "N/A",
                    "requires_human_or_calibrated_visual_review": True,
                },
            },
            None,
        )

    quality = validate_image_quality(img_bytes, min_dimension=spec["min_dimension"])
    freshness = check_freshness(obs_time, max_age_seconds=spec["max_age_seconds"])
    sha256 = img_http["sha256"]

    artifact_path: Optional[str] = None
    if save_dir is not None and quality["valid"]:
        save_dir = Path(save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        safe_ts = (obs_time or acquired_at).replace(":", "").replace("+", "_p")
        ext = "png" if quality.get("format") == "PNG" else "jpg"
        file_path = save_dir / f"{dataset_id}_{safe_ts}_{sha256[:12]}.{ext}"
        if not file_path.exists():
            file_path.write_bytes(img_bytes)
        artifact_path = str(file_path)

    if quality["valid"] and freshness["fresh"]:
        status = "PASS"
    elif quality["valid"]:
        status = "PARTIAL"
    else:
        status = "FAIL"

    record = {
        "source": "cwa_s3_satellite",
        "dataset_id": dataset_id,
        "product_name": spec["name"],
        "product_desc": product_desc,
        "geo_info": geo_info,
        "obs_time": obs_time,
        "issue_time": issue_time,
        "acquired_at": img_http["acquired_at"],
        "url": img_http["url"],
        "http_status": img_http["http_status"],
        "content_type": img_http["content_type"],
        "last_modified": img_http["last_modified"],
        "image_format": quality.get("format"),
        "width": quality["dimensions"][0] if quality.get("dimensions") else None,
        "height": quality["dimensions"][1] if quality.get("dimensions") else None,
        "byte_size": len(img_bytes),
        "payload_sha256": sha256,
        "artifact_path": artifact_path,
        "status": status,
        "meta_error": meta_error,
        "freshness": freshness,
        "quality": quality,
        # Strictly distinguish machine-verified observation metadata from visual inference:
        "inference": {
            "kind": "UNVERIFIED_INFERENCE",
            "cloud_cover_estimate_pct": "N/A",
            "requires_human_or_calibrated_visual_review": True,
            "note": "Original official satellite image and ObsTime verified; pixel-to-cloud inference is NOT performed automatically and must not be treated as station observation.",
        },
    }
    return record, img_bytes
