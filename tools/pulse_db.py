#!/usr/bin/env python3
"""
pulse_db.py - SQLite (WAL) persistence layer for PULSE (Peer Uplink for LAN Shard Exchange).

Stores registered Zero shards and cross-shard messages (queued, deferred, claimed, done,
failed, expired) with atomic claims, idempotency deduplication, TTL expiration, and
hop-count loop protection.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = Path(
    os.environ.get("PULSE_DB_PATH")
    or (
        "/workspace/data/pulse.db"
        if Path("/workspace/data").exists()
        else str(WORKSPACE_ROOT / "data" / "pulse.db")
    )
)

MAX_HOP_COUNT = 3
DEFAULT_TTL_SECONDS = 3600
VALID_MODES = {"notify", "task", "query"}
VALID_STATUSES = {"queued", "deferred", "claimed", "done", "failed", "expired"}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS shards (
    shard_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL DEFAULT '',
    lan_ip TEXT NOT NULL DEFAULT '',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'online',
    meta_json TEXT NOT NULL DEFAULT '{}',
    last_seen_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    msg_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    reply_to TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    from_shard TEXT NOT NULL,
    to_shard TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'task',
    kind TEXT NOT NULL DEFAULT 'agent',
    body TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    hop_count INTEGER NOT NULL DEFAULT 0,
    ttl_seconds INTEGER NOT NULL DEFAULT 3600,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    claimed_by TEXT NOT NULL DEFAULT '',
    defer_reason TEXT NOT NULL DEFAULT '',
    result_text TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    audited INTEGER NOT NULL DEFAULT 0,
    reply_audited INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_messages_to_status ON messages (to_shard, status, created_ts);
CREATE INDEX IF NOT EXISTS idx_messages_corr ON messages (correlation_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idem
    ON messages (idempotency_key) WHERE idempotency_key != '';
"""


@contextmanager
def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
    finally:
        conn.close()


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(_SCHEMA_SQL)


def _row_to_shard(row: sqlite3.Row, stale_after_s: float = 120.0) -> dict[str, Any]:
    now = time.time()
    last_seen = float(row["last_seen_ts"])
    age = max(0.0, now - last_seen)
    effective_status = "stale" if age > stale_after_s else str(row["status"])
    try:
        caps = json.loads(row["capabilities_json"] or "[]")
    except json.JSONDecodeError:
        caps = []
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    return {
        "shard_id": row["shard_id"],
        "hostname": row["hostname"],
        "lan_ip": row["lan_ip"],
        "capabilities": caps,
        "status": effective_status,
        "raw_status": row["status"],
        "meta": meta,
        "last_seen_ts": last_seen,
        "age_seconds": round(age, 1),
    }


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    try:
        result_meta = json.loads(row["result_json"] or "{}")
    except json.JSONDecodeError:
        result_meta = {}
    return {
        "msg_id": row["msg_id"],
        "correlation_id": row["correlation_id"],
        "reply_to": row["reply_to"],
        "idempotency_key": row["idempotency_key"],
        "from_shard": row["from_shard"],
        "to_shard": row["to_shard"],
        "mode": row["mode"],
        "kind": row["kind"],
        "body": row["body"],
        "payload": payload,
        "status": row["status"],
        "hop_count": int(row["hop_count"]),
        "ttl_seconds": int(row["ttl_seconds"]),
        "created_ts": float(row["created_ts"]),
        "updated_ts": float(row["updated_ts"]),
        "claimed_by": row["claimed_by"],
        "defer_reason": row["defer_reason"],
        "result_text": row["result_text"],
        "result": result_meta,
        "audited": bool(row["audited"]),
        "reply_audited": bool(row["reply_audited"]),
    }


def upsert_shard_heartbeat(
    shard_id: str,
    hostname: str = "",
    lan_ip: str = "",
    capabilities: list[str] | None = None,
    status: str = "online",
    meta: dict[str, Any] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    init_db(db_path)
    now = time.time()
    caps_json = json.dumps(capabilities or [])
    meta_json = json.dumps(meta or {})
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO shards (shard_id, hostname, lan_ip, capabilities_json, status, meta_json, last_seen_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shard_id) DO UPDATE SET
                hostname = excluded.hostname,
                lan_ip = excluded.lan_ip,
                capabilities_json = excluded.capabilities_json,
                status = excluded.status,
                meta_json = excluded.meta_json,
                last_seen_ts = excluded.last_seen_ts
            """,
            (shard_id.strip(), hostname.strip(), lan_ip.strip(), caps_json, status.strip(), meta_json, now),
        )
        row = conn.execute("SELECT * FROM shards WHERE shard_id = ?", (shard_id.strip(),)).fetchone()
    return _row_to_shard(row)


def list_shards(
    stale_after_s: float = 120.0,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM shards ORDER BY shard_id ASC").fetchall()
    return [_row_to_shard(r, stale_after_s=stale_after_s) for r in rows]


def expire_stale_messages(db_path: Path | str = DEFAULT_DB_PATH) -> int:
    init_db(db_path)
    now = time.time()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE messages
            SET status = 'expired', updated_ts = ?
            WHERE status IN ('queued', 'deferred')
              AND (created_ts + ttl_seconds) < ?
            """,
            (now, now),
        )
        return cur.rowcount


def enqueue_message(
    from_shard: str,
    to_shard: str,
    body: str,
    mode: str = "task",
    kind: str = "agent",
    payload: dict[str, Any] | None = None,
    correlation_id: str = "",
    reply_to: str = "",
    idempotency_key: str = "",
    hop_count: int = 0,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    init_db(db_path)
    mode_clean = (mode or "task").strip().lower()
    if mode_clean not in VALID_MODES:
        raise ValueError(f"Invalid mode '{mode}'. Must be one of {sorted(VALID_MODES)}")
    if hop_count > MAX_HOP_COUNT:
        raise ValueError(f"Hop count {hop_count} exceeds maximum allowed ({MAX_HOP_COUNT})")

    now = time.time()
    msg_id = f"pls-{int(now)}-{uuid.uuid4().hex[:8]}"
    corr = correlation_id.strip() or msg_id
    idem = idempotency_key.strip()

    with get_connection(db_path) as conn:
        if idem:
            existing = conn.execute(
                "SELECT * FROM messages WHERE idempotency_key = ?", (idem,)
            ).fetchone()
            if existing:
                return _row_to_message(existing)

        conn.execute(
            """
            INSERT INTO messages (
                msg_id, correlation_id, reply_to, idempotency_key,
                from_shard, to_shard, mode, kind, body, payload_json,
                status, hop_count, ttl_seconds, created_ts, updated_ts
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                msg_id,
                corr,
                reply_to.strip(),
                idem,
                from_shard.strip(),
                to_shard.strip(),
                mode_clean,
                (kind or "agent").strip().lower(),
                body,
                json.dumps(payload or {}),
                int(hop_count),
                int(ttl_seconds),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
    return _row_to_message(row)


def get_message(msg_id: str, db_path: Path | str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
    return _row_to_message(row) if row else None


def fetch_inbox(
    to_shard: str,
    claim: bool = False,
    claimed_by: str = "",
    include_deferred: bool = False,
    limit: int = 10,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Fetch queued (and optionally deferred) messages for a shard, atomically claiming if requested."""
    init_db(db_path)
    expire_stale_messages(db_path)
    statuses = ("queued", "deferred") if include_deferred else ("queued",)
    placeholders = ",".join("?" for _ in statuses)
    now = time.time()

    with get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                f"""
                SELECT * FROM messages
                WHERE to_shard = ? AND status IN ({placeholders})
                ORDER BY created_ts ASC
                LIMIT ?
                """,
                (to_shard.strip(), *statuses, int(limit)),
            ).fetchall()

            results: list[dict[str, Any]] = []
            if claim and rows:
                claimer = (claimed_by or to_shard).strip()
                ids = [r["msg_id"] for r in rows]
                id_ph = ",".join("?" for _ in ids)
                conn.execute(
                    f"""
                    UPDATE messages
                    SET status = 'claimed', claimed_by = ?, updated_ts = ?
                    WHERE msg_id IN ({id_ph})
                    """,
                    (claimer, now, *ids),
                )
                refetched = conn.execute(
                    f"SELECT * FROM messages WHERE msg_id IN ({id_ph}) ORDER BY created_ts ASC",
                    ids,
                ).fetchall()
                results = [_row_to_message(r) for r in refetched]
            else:
                results = [_row_to_message(r) for r in rows]
            conn.execute("COMMIT")
            return results
        except Exception:
            conn.execute("ROLLBACK")
            raise


def defer_message(
    msg_id: str,
    reason: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """Mark a message as deferred (e.g. desktop GPU busy gaming) so it auto-resumes when idle."""
    init_db(db_path)
    now = time.time()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE messages
            SET status = 'deferred', defer_reason = ?, updated_ts = ?, reply_audited = 0
            WHERE msg_id = ? AND status IN ('queued', 'claimed', 'deferred')
            """,
            (reason.strip(), now, msg_id),
        )
        row = conn.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
    return _row_to_message(row) if row else None


def reply_message(
    msg_id: str,
    result_text: str,
    status: str = "done",
    result_meta: dict[str, Any] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """Complete or fail a message with its reply payload."""
    init_db(db_path)
    st = status.strip().lower()
    if st not in ("done", "failed"):
        raise ValueError("Reply status must be 'done' or 'failed'")
    now = time.time()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE messages
            SET status = ?, result_text = ?, result_json = ?, updated_ts = ?, reply_audited = 0
            WHERE msg_id = ?
            """,
            (st, result_text, json.dumps(result_meta or {}), now, msg_id),
        )
        row = conn.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
    return _row_to_message(row) if row else None


def fetch_unaudited_events(
    limit: int = 20,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Return messages needing an initial or completion/deferral 1-line audit receipt."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE audited = 0
               OR (status IN ('deferred', 'done', 'failed') AND reply_audited = 0)
            ORDER BY updated_ts ASC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [_row_to_message(r) for r in rows]


def mark_audited(
    msg_id: str,
    initial: bool = False,
    reply: bool = False,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    init_db(db_path)
    updates: list[str] = []
    if initial:
        updates.append("audited = 1")
    if reply:
        updates.append("reply_audited = 1")
    if not updates:
        return
    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE messages SET {', '.join(updates)} WHERE msg_id = ?", (msg_id,))
