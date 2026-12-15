"""Reliability primitives for WP-06: redaction, retries, cooldowns, freshness, schema validation."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


SENSITIVE_QUERY_KEYS = frozenset(
    {"authorization", "apikey", "api_key", "key", "token", "access_token", "secret"}
)

CWA_SENTINEL_STRINGS = frozenset(
    {"", "-99", "-99.0", "-99.00", "-998", "-998.0", "-999", "-999.0", "x", "X", "&", "/", "--", "null", "None"}
)

_SECRET_PATTERNS = [
    re.compile(r"(Authorization\s*[=:]\s*)(?:Bearer\s+)?[A-Za-z0-9._\-]{6,}", re.I),
    re.compile(r"\bCWA-[A-Za-z0-9\-]{8,}\b"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.I),
    re.compile(r"((?:api_?key|token|secret)\s*[=:]\s*)[A-Za-z0-9._\-]{6,}", re.I),
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_timestamp(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    cleaned = ts.strip()
    if not cleaned or cleaned in CWA_SENTINEL_STRINGS:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_url(url: str) -> str:
    """Remove secret-bearing query parameters from URLs before logging or storing."""
    if not url:
        return ""
    parts = urlsplit(url)
    if not parts.query:
        return url
    safe_pairs = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() in SENSITIVE_QUERY_KEYS:
            safe_pairs.append((k, "[REDACTED]"))
        else:
            safe_pairs.append((k, v))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(safe_pairs), ""))


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact credentials, tokens, and API keys from any log or error string."""
    if not text:
        return ""
    out = str(text)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def compute_content_hash(payload: Any) -> str:
    """Deterministic SHA-256 content hash for append-only deduplication."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_cwa_numeric(raw: Any) -> Optional[float]:
    """Convert CWA numeric field to float, mapping sentinel values (-99, -998, -999, X, etc.) to None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= -90.0:
            return None
        return val
    s = str(raw).strip()
    if s in CWA_SENTINEL_STRINGS:
        return None
    if s.upper() == "T":  # Trace precipitation (< 0.1 mm)
        return 0.0
    try:
        val = float(s)
    except ValueError:
        return None
    if val <= -90.0:
        return None
    return val


def normalize_cwa_text(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = str(raw).strip()
    if s in CWA_SENTINEL_STRINGS:
        return None
    return s


def check_freshness(
    timestamp_iso: Optional[str],
    max_age_seconds: int,
    now_utc: Optional[datetime] = None,
    allow_future_skew_seconds: int = 300,
) -> Dict[str, Any]:
    """Check whether an observation/forecast/satellite timestamp is within freshness bounds."""
    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    dt = parse_iso_timestamp(timestamp_iso)
    if dt is None:
        return {
            "fresh": False,
            "age_seconds": None,
            "max_age_seconds": max_age_seconds,
            "reason": "missing_or_invalid_timestamp",
        }
    age = (now_dt - dt).total_seconds()
    if age < -allow_future_skew_seconds:
        return {
            "fresh": False,
            "age_seconds": round(age, 1),
            "max_age_seconds": max_age_seconds,
            "reason": "timestamp_in_future",
        }
    if age > max_age_seconds:
        return {
            "fresh": False,
            "age_seconds": round(age, 1),
            "max_age_seconds": max_age_seconds,
            "reason": "stale_beyond_threshold",
        }
    return {
        "fresh": True,
        "age_seconds": round(max(0.0, age), 1),
        "max_age_seconds": max_age_seconds,
        "reason": "ok",
    }


class CooldownTracker:
    """Thread-safe per-source rate-limit (HTTP 429) cooldown tracker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._retry_at: Dict[str, float] = {}
        self._fail_count: Dict[str, int] = {}

    def is_cooling_down(self, key: str, now_mono: Optional[float] = None) -> Tuple[bool, float]:
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            until = self._retry_at.get(key, 0.0)
            if now < until:
                return True, round(until - now, 1)
            return False, 0.0

    def record_success(self, key: str) -> None:
        with self._lock:
            self._retry_at.pop(key, None)
            self._fail_count.pop(key, None)

    def record_rate_limit(
        self,
        key: str,
        retry_after_header: Optional[str] = None,
        now_mono: Optional[float] = None,
    ) -> float:
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            count = self._fail_count.get(key, 0) + 1
            self._fail_count[key] = count
            delay = float(min(21600, 1800 * (2 ** min(count - 1, 4))))
            if retry_after_header:
                try:
                    delay = max(delay, float(int(retry_after_header.strip())))
                except ValueError:
                    try:
                        hdr_dt = parsedate_to_datetime(retry_after_header.strip())
                        if hdr_dt.tzinfo is None:
                            hdr_dt = hdr_dt.replace(tzinfo=timezone.utc)
                        delay = max(delay, (hdr_dt - datetime.now(timezone.utc)).total_seconds())
                    except (ValueError, TypeError, OverflowError):
                        pass
            self._retry_at[key] = now + delay
            return delay


def fetch_with_retry(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
    max_retries: int = 2,
    backoff_base: float = 0.5,
    max_bytes: int = 25_000_000,
    cooldown: Optional[CooldownTracker] = None,
    source_key: Optional[str] = None,
    extra_secrets: Iterable[str] = (),
    urlopen_fn: Optional[Callable[..., Any]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bytes, Dict[str, Any]]:
    """Fetch bytes from URL with bounded retries, 429 cooldown handling, and secret redaction."""
    key = source_key or sanitize_url(url)
    if cooldown is not None:
        active, remaining = cooldown.is_cooling_down(key)
        if active:
            raise RuntimeError(f"Rate-limit cooldown active for {key} ({remaining}s remaining)")

    req_headers = {"User-Agent": "DDSWeatherCollector/0.2 (personal weather research)", "Accept": "*/*"}
    if headers:
        req_headers.update(headers)

    opener = urlopen_fn or urlopen
    last_error: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        started = time.monotonic()
        try:
            req = Request(url, headers=req_headers)
            with opener(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError(f"Response exceeded limit of {max_bytes} bytes")
                latency_ms = int((time.monotonic() - started) * 1000)
                if cooldown is not None:
                    cooldown.record_success(key)
                meta = {
                    "url": sanitize_url(getattr(resp, "url", url)),
                    "http_status": getattr(resp, "status", 200),
                    "content_type": resp.headers.get("Content-Type") if getattr(resp, "headers", None) else None,
                    "last_modified": resp.headers.get("Last-Modified") if getattr(resp, "headers", None) else None,
                    "etag": resp.headers.get("ETag") if getattr(resp, "headers", None) else None,
                    "acquired_at": utc_now_iso(),
                    "byte_size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "attempts": attempt + 1,
                    "latency_ms": latency_ms,
                }
                return raw, meta
        except HTTPError as exc:
            last_error = exc
            if exc.code == 429:
                retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
                if cooldown is not None:
                    cooldown.record_rate_limit(key, retry_hdr)
                raise RuntimeError(
                    redact_secrets(f"HTTP 429 rate-limited on {sanitize_url(url)}", extra_secrets)
                ) from exc
            if exc.code in (400, 401, 403, 404):
                # Do not retry deterministic client/auth errors
                raise RuntimeError(
                    redact_secrets(f"HTTP {exc.code} on {sanitize_url(url)}: {exc.reason}", extra_secrets)
                ) from exc
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = exc

        if attempt < max_retries:
            sleep_fn(backoff_base * (2 ** attempt))

    raise RuntimeError(
        redact_secrets(
            f"Fetch failed after {max_retries + 1} attempts for {sanitize_url(url)}: {last_error}",
            extra_secrets,
        )
    )


def validate_observation_schema(record: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate normalized station observation schema before storage."""
    errors: List[str] = []
    for req_field in ("source", "dataset_id", "station_id", "obs_time", "acquired_at", "data_status"):
        if not record.get(req_field):
            errors.append(f"missing_required:{req_field}")
    if record.get("obs_time") and parse_iso_timestamp(record["obs_time"]) is None:
        errors.append("invalid_obs_time")
    if record.get("acquired_at") and parse_iso_timestamp(record["acquired_at"]) is None:
        errors.append("invalid_acquired_at")

    vars_dict = record.get("variables") or {}
    if not isinstance(vars_dict, dict):
        errors.append("variables_not_dict")
    else:
        temp = vars_dict.get("temperature_c")
        if temp is not None and not (-30.0 <= float(temp) <= 50.0):
            errors.append("temperature_out_of_physical_range")
        rh = vars_dict.get("relative_humidity_pct")
        if rh is not None and not (0.0 <= float(rh) <= 100.0):
            errors.append("humidity_out_of_physical_range")
        ws = vars_dict.get("wind_speed_ms")
        if ws is not None and not (0.0 <= float(ws) <= 100.0):
            errors.append("wind_speed_out_of_physical_range")

    return (len(errors) == 0), errors


def validate_forecast_schema(record: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Validate normalized forecast row schema before storage."""
    errors: List[str] = []
    for req_field in ("source", "model", "valid_time", "acquired_at"):
        if not record.get(req_field):
            errors.append(f"missing_required:{req_field}")
    if record.get("valid_time") and parse_iso_timestamp(record["valid_time"]) is None:
        errors.append("invalid_valid_time")
    if record.get("acquired_at") and parse_iso_timestamp(record["acquired_at"]) is None:
        errors.append("invalid_acquired_at")

    vars_dict = record.get("variables") or {}
    if not isinstance(vars_dict, dict):
        errors.append("variables_not_dict")
    else:
        for cc_key in ("cloud_cover_pct", "cloud_cover_low_pct", "cloud_cover_mid_pct", "cloud_cover_high_pct"):
            val = vars_dict.get(cc_key)
            if val is not None and not (0.0 <= float(val) <= 100.0):
                errors.append(f"{cc_key}_out_of_range")

    return (len(errors) == 0), errors
