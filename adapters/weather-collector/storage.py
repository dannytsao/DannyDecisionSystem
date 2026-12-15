"""WP-04: Append-only persistent SQLite storage for forecasts, observations, satellite, and decisions.

Design guarantees:
- Append-only immutability enforced at the database layer via SQLite triggers (UPDATE/DELETE rejected).
- Content-hash deduplication prevents duplicate rows on retries or overlapping cron runs.
- Preserves issue_time, run_time (model_init_utc or explicit null), valid_time/obs_time, acquired_at,
  source, provenance, and payload_sha256.
- Tracks collection run outcomes and redacted failure logs to compute Gate 2 (>=95% 7-day target).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from reliability import compute_content_hash, redact_secrets, utc_now_iso


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    location_key TEXT NOT NULL,
    issue_time TEXT,
    run_time TEXT,
    valid_time TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    variables_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    source TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    station_id TEXT NOT NULL,
    station_name TEXT NOT NULL,
    county TEXT,
    town TEXT,
    station_lat REAL,
    station_lon REAL,
    station_alt_m REAL,
    obs_time TEXT NOT NULL,
    issue_time TEXT,
    acquired_at TEXT NOT NULL,
    data_status TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    variables_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS satellite_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    product_desc TEXT,
    obs_time TEXT,
    issue_time TEXT,
    acquired_at TEXT NOT NULL,
    http_status INTEGER,
    content_type TEXT,
    image_format TEXT,
    width INTEGER,
    height INTEGER,
    byte_size INTEGER,
    payload_sha256 TEXT NOT NULL,
    artifact_path TEXT,
    quality_json TEXT NOT NULL,
    inference_json TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    decision TEXT NOT NULL,
    confidence TEXT NOT NULL,
    disagreement_flag INTEGER NOT NULL DEFAULT 0,
    evidence_refs_json TEXT NOT NULL,
    rationale_json TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS collection_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    source TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    status TEXT NOT NULL,
    records_inserted INTEGER NOT NULL DEFAULT 0,
    records_deduplicated INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    latency_ms INTEGER,
    error_redacted TEXT
);

CREATE TABLE IF NOT EXISTS failure_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logged_at TEXT NOT NULL,
    source TEXT NOT NULL,
    dataset_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    error_type TEXT NOT NULL,
    error_message_redacted TEXT NOT NULL,
    context_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_forecasts_case_valid ON forecasts(case_id, valid_time, model);
CREATE INDEX IF NOT EXISTS idx_observations_case_obs ON observations(case_id, obs_time, station_id);
CREATE INDEX IF NOT EXISTS idx_decisions_case_time ON decisions(case_id, decided_at);
CREATE INDEX IF NOT EXISTS idx_runs_finished ON collection_runs(finished_at, source);
"""

APPEND_ONLY_TABLES = ("forecasts", "observations", "satellite_evidence", "decisions")


class AppendOnlyStore:
    """Append-only SQLite store preserving weather evidence across restarts."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            for table in APPEND_ONLY_TABLES:
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS prevent_update_{table}
                    BEFORE UPDATE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, '{table} is append-only; UPDATE is prohibited');
                    END;
                    """
                )
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS prevent_delete_{table}
                    BEFORE DELETE ON {table}
                    BEGIN
                        SELECT RAISE(ABORT, '{table} is append-only; DELETE is prohibited');
                    END;
                    """
                )

    def append_forecast(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        """Append a normalized forecast record; deduplicate identical snapshots by content_hash."""
        dedup_basis = {
            "case_id": record["case_id"],
            "source": record["source"],
            "model": record["model"],
            "location_key": record["location_key"],
            "issue_time": record.get("issue_time"),
            "run_time": record.get("run_time"),
            "valid_time": record["valid_time"],
            "variables": record["variables"],
            "payload_sha256": record["payload_sha256"],
        }
        content_hash = compute_content_hash(dedup_basis)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO forecasts (
                    case_id, source, model, location_key, issue_time, run_time,
                    valid_time, acquired_at, provenance_json, variables_json,
                    payload_sha256, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["case_id"],
                    record["source"],
                    record["model"],
                    record["location_key"],
                    record.get("issue_time"),
                    record.get("run_time"),
                    record["valid_time"],
                    record["acquired_at"],
                    json.dumps(record.get("provenance", {}), ensure_ascii=False, sort_keys=True),
                    json.dumps(record["variables"], ensure_ascii=False, sort_keys=True),
                    record["payload_sha256"],
                    content_hash,
                ),
            )
            return (cur.rowcount == 1), content_hash

    def append_observation(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        """Append a normalized station observation record with content-hash deduplication."""
        dedup_basis = {
            "case_id": record["case_id"],
            "source": record["source"],
            "dataset_id": record["dataset_id"],
            "station_id": record["station_id"],
            "obs_time": record["obs_time"],
            "data_status": record["data_status"],
            "variables": record["variables"],
        }
        content_hash = compute_content_hash(dedup_basis)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO observations (
                    case_id, source, dataset_id, station_id, station_name,
                    county, town, station_lat, station_lon, station_alt_m,
                    obs_time, issue_time, acquired_at, data_status,
                    provenance_json, variables_json, payload_sha256, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["case_id"],
                    record["source"],
                    record["dataset_id"],
                    record["station_id"],
                    record.get("station_name", ""),
                    record.get("county"),
                    record.get("town"),
                    record.get("station_lat"),
                    record.get("station_lon"),
                    record.get("station_alt_m"),
                    record["obs_time"],
                    record.get("issue_time"),
                    record["acquired_at"],
                    record["data_status"],
                    json.dumps(record.get("provenance", {}), ensure_ascii=False, sort_keys=True),
                    json.dumps(record["variables"], ensure_ascii=False, sort_keys=True),
                    record["payload_sha256"],
                    content_hash,
                ),
            )
            return (cur.rowcount == 1), content_hash

    def append_satellite(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        """Append satellite image metadata & verification record."""
        dedup_basis = {
            "source": record["source"],
            "dataset_id": record["dataset_id"],
            "obs_time": record.get("obs_time"),
            "payload_sha256": record["payload_sha256"],
        }
        content_hash = compute_content_hash(dedup_basis)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO satellite_evidence (
                    source, dataset_id, product_desc, obs_time, issue_time, acquired_at,
                    http_status, content_type, image_format, width, height, byte_size,
                    payload_sha256, artifact_path, quality_json, inference_json, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["source"],
                    record["dataset_id"],
                    record.get("product_desc"),
                    record.get("obs_time"),
                    record.get("issue_time"),
                    record["acquired_at"],
                    record.get("http_status"),
                    record.get("content_type"),
                    record.get("image_format"),
                    record.get("width"),
                    record.get("height"),
                    record.get("byte_size"),
                    record["payload_sha256"],
                    record.get("artifact_path"),
                    json.dumps(record.get("quality", {}), ensure_ascii=False, sort_keys=True),
                    json.dumps(record.get("inference", {}), ensure_ascii=False, sort_keys=True),
                    content_hash,
                ),
            )
            return (cur.rowcount == 1), content_hash

    def append_decision(self, record: Dict[str, Any]) -> Tuple[bool, str]:
        """Append an immutable decision record (preserves original decisions for audit)."""
        dedup_basis = {
            "case_id": record["case_id"],
            "policy_version": record["policy_version"],
            "decided_at": record["decided_at"],
            "window_start": record["window_start"],
            "window_end": record["window_end"],
            "decision": record["decision"],
            "confidence": record["confidence"],
            "disagreement_flag": bool(record.get("disagreement_flag", False)),
            "evidence_refs": record.get("evidence_refs", {}),
        }
        content_hash = compute_content_hash(dedup_basis)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO decisions (
                    case_id, policy_version, decided_at, window_start, window_end,
                    decision, confidence, disagreement_flag, evidence_refs_json,
                    rationale_json, content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["case_id"],
                    record["policy_version"],
                    record["decided_at"],
                    record["window_start"],
                    record["window_end"],
                    record["decision"],
                    record["confidence"],
                    1 if record.get("disagreement_flag") else 0,
                    json.dumps(record.get("evidence_refs", {}), ensure_ascii=False, sort_keys=True),
                    json.dumps(record.get("rationale", {}), ensure_ascii=False, sort_keys=True),
                    content_hash,
                ),
            )
            return (cur.rowcount == 1), content_hash

    def record_collection_run(
        self,
        *,
        run_id: str,
        started_at: str,
        finished_at: str,
        source: str,
        dataset_id: str,
        status: str,
        records_inserted: int = 0,
        records_deduplicated: int = 0,
        http_status: Optional[int] = None,
        latency_ms: Optional[int] = None,
        error: Optional[str] = None,
        extra_secrets: Tuple[str, ...] = (),
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO collection_runs (
                    run_id, started_at, finished_at, source, dataset_id, status,
                    records_inserted, records_deduplicated, http_status, latency_ms, error_redacted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    started_at,
                    finished_at,
                    source,
                    dataset_id,
                    status,
                    records_inserted,
                    records_deduplicated,
                    http_status,
                    latency_ms,
                    redact_secrets(error, extra_secrets) if error else None,
                ),
            )

    def record_failure(
        self,
        *,
        source: str,
        dataset_id: str,
        stage: str,
        error_type: str,
        error_message: str,
        context: Optional[Dict[str, Any]] = None,
        extra_secrets: Tuple[str, ...] = (),
    ) -> None:
        safe_msg = redact_secrets(error_message, extra_secrets)
        safe_ctx_str = redact_secrets(
            json.dumps(context or {}, ensure_ascii=False, sort_keys=True),
            extra_secrets,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO failure_logs (
                    logged_at, source, dataset_id, stage, error_type,
                    error_message_redacted, context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    source,
                    dataset_id,
                    stage,
                    error_type,
                    safe_msg,
                    safe_ctx_str,
                ),
            )

    def query_forecasts(
        self,
        case_id: Optional[str] = None,
        valid_start: Optional[str] = None,
        valid_end: Optional[str] = None,
        model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if case_id:
            clauses.append("case_id = ?")
            params.append(case_id)
        if valid_start:
            clauses.append("valid_time >= ?")
            params.append(valid_start)
        if valid_end:
            clauses.append("valid_time <= ?")
            params.append(valid_end)
        if model:
            clauses.append("model = ?")
            params.append(model)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM forecasts {where} ORDER BY valid_time ASC, acquired_at ASC",
                params,
            ).fetchall()
        return [self._hydrate_forecast(r) for r in rows]

    def query_observations(
        self,
        case_id: Optional[str] = None,
        obs_start: Optional[str] = None,
        obs_end: Optional[str] = None,
        station_ids: Optional[List[str]] = None,
        only_observed: bool = False,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if case_id:
            clauses.append("case_id = ?")
            params.append(case_id)
        if obs_start:
            clauses.append("obs_time >= ?")
            params.append(obs_start)
        if obs_end:
            clauses.append("obs_time <= ?")
            params.append(obs_end)
        if station_ids:
            placeholders = ",".join("?" for _ in station_ids)
            clauses.append(f"station_id IN ({placeholders})")
            params.extend(station_ids)
        if only_observed:
            clauses.append("data_status = 'OBSERVED'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM observations {where} ORDER BY obs_time ASC, station_id ASC",
                params,
            ).fetchall()
        return [self._hydrate_observation(r) for r in rows]

    def query_decisions(self, case_id: Optional[str] = None) -> List[Dict[str, Any]]:
        where = "WHERE case_id = ?" if case_id else ""
        params = [case_id] if case_id else []
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM decisions {where} ORDER BY decided_at ASC, id ASC",
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["disagreement_flag"] = bool(d["disagreement_flag"])
            d["evidence_refs"] = json.loads(d.pop("evidence_refs_json"))
            d["rationale"] = json.loads(d.pop("rationale_json"))
            out.append(d)
        return out

    def query_satellite(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM satellite_evidence ORDER BY acquired_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["quality"] = json.loads(d.pop("quality_json"))
            d["inference"] = json.loads(d.pop("inference_json"))
            out.append(d)
        return out

    def table_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        with self._connect() as conn:
            for t in (
                "forecasts",
                "observations",
                "satellite_evidence",
                "decisions",
                "collection_runs",
                "failure_logs",
            ):
                counts[t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        return counts

    def get_reliability_metrics(self, window_days: int = 7) -> Dict[str, Any]:
        """Compute Gate 2 reliability metrics with explicit numerator/denominator."""
        since_iso = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, dataset_id, status, finished_at FROM collection_runs WHERE finished_at >= ? ORDER BY finished_at ASC",
                (since_iso,),
            ).fetchall()
        total = len(rows)
        passed = sum(1 for r in rows if r["status"] == "PASS")
        partial = sum(1 for r in rows if r["status"] == "PARTIAL")
        failed = sum(1 for r in rows if r["status"] == "FAIL")

        if total == 0:
            return {
                "window_days": window_days,
                "since_utc": since_iso,
                "total_runs": 0,
                "pass_runs": 0,
                "partial_runs": 0,
                "fail_runs": 0,
                "strict_pass_rate_pct": "N/A",
                "effective_availability_pct": "N/A",
                "observed_span_hours": 0.0,
                "gate2_7day_95pct_status": "PENDING_INSUFFICIENT_SPAN",
            }

        first_ts = datetime.fromisoformat(rows[0]["finished_at"].replace("Z", "+00:00"))
        last_ts = datetime.fromisoformat(rows[-1]["finished_at"].replace("Z", "+00:00"))
        span_hours = round((last_ts - first_ts).total_seconds() / 3600.0, 2)
        strict_pct = round(100.0 * passed / total, 2)
        avail_pct = round(100.0 * (passed + partial) / total, 2)
        if span_hours < window_days * 24.0 * 0.9:
            gate_status = "PENDING_INSUFFICIENT_SPAN"
        elif strict_pct >= 95.0:
            gate_status = "PASS"
        else:
            gate_status = "FAIL"

        return {
            "window_days": window_days,
            "since_utc": since_iso,
            "total_runs": total,
            "pass_runs": passed,
            "partial_runs": partial,
            "fail_runs": failed,
            "strict_pass_rate_pct": strict_pct,
            "effective_availability_pct": avail_pct,
            "observed_span_hours": span_hours,
            "gate2_7day_95pct_status": gate_status,
        }

    @staticmethod
    def _hydrate_forecast(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["provenance"] = json.loads(d.pop("provenance_json"))
        d["variables"] = json.loads(d.pop("variables_json"))
        return d

    @staticmethod
    def _hydrate_observation(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["provenance"] = json.loads(d.pop("provenance_json"))
        d["variables"] = json.loads(d.pop("variables_json"))
        return d
