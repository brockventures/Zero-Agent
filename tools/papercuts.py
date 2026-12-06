#!/usr/bin/env python3
"""
papercuts.py — Deduplicated Papercut Bug Queue & Quiet Auto-Drain Engine

Allows Zero, Vulcan, Ivy, and FORGE workers to file out-of-scope papercut bugs
into a deduplicated SQLite table (`papercuts` in `forge.db`) with strict anti-slop
and prohibited-path guardrails, and provides a quiet periodic auto-drain that
batches verified papercuts into serialized FORGE builds when idle and healthy.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(1, str(_REPO_ROOT / "tools"))

try:
    from tools.forge import (
        FORGE_DB_PATH,
        ZERO_OPS_CHANNEL_ID,
        enqueue_build,
        get_db_connection,
        has_active_forge_builds,
        init_forge_db,
    )
except ImportError:
    from forge import (  # type: ignore[no-redef]
        FORGE_DB_PATH,
        ZERO_OPS_CHANNEL_ID,
        enqueue_build,
        get_db_connection,
        has_active_forge_builds,
        init_forge_db,
    )

try:
    from tools.quota_poller import get_latest_quota
except ImportError:
    try:
        from quota_poller import get_latest_quota  # type: ignore[no-redef]
    except ImportError:
        def get_latest_quota(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {}


MAX_PAPERCUT_ATTEMPTS = 2
MIN_SYMPTOM_CHARS = 15

VALID_SEVERITIES = ("critical", "high", "medium", "low")
ACTIVE_DEDUPE_STATUSES = ("open", "queued", "in_progress")
VALID_STATUSES = (
    "open",
    "queued",
    "in_progress",
    "fixed",
    "needs_human",
    "wontfix",
    "dismissed",
    "duplicate",
)

# Concrete defect/failure indicators that distinguish real bugs from pure style/refactor nits.
_CONCRETE_BUG_RE = re.compile(
    r"\b("
    r"bug|error|fail(?:s|ed|ing|ure)?|crash(?:es|ed|ing)?|exception|traceback|"
    r"timeout|timed\s+out|hang(?:s|ing)?|hung|deadlock|leak(?:s|ed|ing)?|"
    r"wrong|broken|incorrect|invalid|unhandled|uncaught|race\s+condition|"
    r"stale|corrupt(?:ed|ion)?|overflow|underflow|mismatch|regression|"
    r"duplicate(?:s|d)?|drops?|ignores?|never\s+runs?|panic(?:s|ked)?|"
    r"raises?|exit\s+code|non-zero|status\s+(?:4\d\d|5\d\d)|404|500|502|503|"
    r"off-by-one|infinite\s+loop|null\s+pointer|none\s+type|keyerror|typeerror|"
    r"valueerror|attributeerror|indexerror|importerror|runtimeerror|oserror"
    r")\b",
    re.IGNORECASE,
)

# Explicit speculative / style-only / cosmetic anti-slop patterns.
_EXPLICIT_SLOP_RE = re.compile(
    r"\b("
    r"style[- ]only|cosmetic[- ]only|formatting[- ]only|whitespace[- ]only|"
    r"lint[- ]nit|style\s+nit|naming\s+nit|pure\s+refactor|speculative\s+refactor|"
    r"speculative\s+optimization|might\s+be\s+nice|could\s+be\s+cleaner|"
    r"would\s+look\s+cleaner|nice\s+to\s+have|consider\s+refactoring|"
    r"optional\s+cleanup|bikeshed(?:ding)?"
    r")\b",
    re.IGNORECASE,
)

# Leading refactor/style-only phrasing when no concrete defect signal exists.
_STYLE_ACTION_RE = re.compile(
    r"^\s*(?:"
    r"refactor|rename|reformat|prettify|beautify|clean\s*up|cleanup|"
    r"add\s+(?:docstrings?|comments?|type\s*(?:hints?|annotations?))|"
    r"fix\s+(?:formatting|indentation|whitespace|code\s+style|naming)|"
    r"improve\s+(?:readability|naming|style|code\s+style)"
    r")\b",
    re.IGNORECASE,
)

_MISSING_DOCS_ONLY_RE = re.compile(
    r"\bmissing\s+(?:docstrings?|comments?|type\s*(?:hints?|annotations?))\b",
    re.IGNORECASE,
)


def init_papercuts_db(db_path: Path | str = FORGE_DB_PATH) -> None:
    """Create the `papercuts` table and indexes idempotently in WAL-mode SQLite."""
    with get_db_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS papercuts (
                id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                title TEXT NOT NULL,
                repo TEXT NOT NULL,
                target_files_json TEXT NOT NULL,
                symptom TEXT NOT NULL,
                evidence TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'low',
                filed_by TEXT NOT NULL DEFAULT 'zero',
                status TEXT NOT NULL DEFAULT 'open',
                attempts INTEGER NOT NULL DEFAULT 0,
                build_id TEXT,
                resolution_note TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_papercuts_status_repo
                ON papercuts (status, repo);

            CREATE INDEX IF NOT EXISTS idx_papercuts_fingerprint
                ON papercuts (fingerprint);
            """
        )


def _normalize_repo(repo: str) -> str:
    """Normalize a repository path string deterministically."""
    raw = str(repo or "").strip().replace("\\", "/")
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    if norm != "/":
        norm = norm.rstrip("/")
    return norm


def _normalize_target_path(raw_path: str) -> tuple[str, str]:
    """Normalize a target file path, returning (normalized_display, raw_norm_with_slash)."""
    cleaned = str(raw_path or "").strip().replace("\\", "/")
    if not cleaned:
        return "", ""
    norm = posixpath.normpath(cleaned)
    display = norm
    while display.startswith("./"):
        display = display[2:]
    if display.startswith("/") and len(display) > 1:
        display = display.lstrip("/")
    return display, norm


def _coerce_target_files(target_files: Any) -> list[str]:
    """Coerce target_files from list/tuple/set or comma-separated string into normalized list."""
    if target_files is None:
        return []
    if isinstance(target_files, str):
        raw_items = [part.strip() for part in target_files.split(",")]
    elif isinstance(target_files, (list, tuple, set)):
        raw_items = [str(item).strip() for item in target_files]
    else:
        return []

    seen: set[str] = set()
    normalized: list[str] = []
    for item in raw_items:
        if not item:
            continue
        display, _ = _normalize_target_path(item)
        if not display or display in seen:
            continue
        seen.add(display)
        normalized.append(display)
    return normalized


def _is_prohibited_path(raw_path: str) -> str | None:
    """Return reason string if `raw_path` matches a prohibited secret/infra path or escapes repo."""
    display, norm = _normalize_target_path(raw_path)
    if not norm or norm in (".", "..") or norm.startswith("../") or display.startswith("../"):
        return f"Path traversal or empty target path is prohibited: '{raw_path}'"

    check_path = norm.lstrip("/").lower()
    parts = [p for p in check_path.split("/") if p]
    basename = parts[-1] if parts else ""

    if "secrets" in parts:
        return f"Prohibited secret path '{raw_path}' (/secrets/ is blocked)"
    if (
        basename == ".env"
        or basename.startswith(".env.")
        or basename.endswith(".env")
        or ".env" in parts
    ):
        return f"Prohibited environment file '{raw_path}' (.env is blocked)"
    if "docker-compose" in check_path:
        return f"Prohibited compose file '{raw_path}' (docker-compose is blocked)"
    if basename in ("compose.yml", "compose.yaml") or (
        basename.startswith("compose.") and basename.endswith((".yml", ".yaml"))
    ):
        return f"Prohibited compose file '{raw_path}' ({basename} is blocked)"
    if (
        basename == "dockerfile"
        or basename.startswith("dockerfile.")
        or basename.endswith(".dockerfile")
    ):
        return f"Prohibited Dockerfile '{raw_path}' (Dockerfile is blocked)"
    if (
        "systemd" in parts
        or "systemd" in basename
        or basename.endswith((".service", ".timer"))
    ):
        return f"Prohibited systemd path '{raw_path}' (systemd is blocked)"
    return None


def _is_speculative_or_style_only(title: str, symptom: str) -> str | None:
    """Return reason string if the entry is speculative or pure style/refactor slop."""
    combined = f"{title} {symptom}".strip()
    if _EXPLICIT_SLOP_RE.search(combined):
        return "Speculative or style-only entries are prohibited; file only concrete observed bugs."

    scrubbed = _MISSING_DOCS_ONLY_RE.sub("", combined)
    has_concrete_defect = bool(_CONCRETE_BUG_RE.search(scrubbed))
    if not has_concrete_defect:
        if _STYLE_ACTION_RE.search(title) or _STYLE_ACTION_RE.search(symptom):
            return "Pure refactor/style requests without concrete observed failure signals are prohibited."
        if _MISSING_DOCS_ONLY_RE.search(combined):
            return "Docstring/comment/annotation-only requests are prohibited; file concrete bugs only."
    return None


def compute_fingerprint(
    repo: str,
    target_files: list[str] | tuple[str, ...] | str,
    symptom: str,
) -> str:
    """Compute a deterministic SHA-256 fingerprint from normalized repo, target_files, and symptom."""
    norm_repo = _normalize_repo(repo)
    norm_files = sorted(_coerce_target_files(target_files))
    norm_symptom = " ".join(str(symptom or "").strip().lower().split())
    payload = json.dumps(
        {
            "repo": norm_repo,
            "target_files": norm_files,
            "symptom": norm_symptom,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def validate_papercut(
    title: str,
    repo: str,
    target_files: list[str] | tuple[str, ...] | str,
    symptom: str,
    evidence: str = "",
    severity: str = "low",
    filed_by: str = "zero",
) -> tuple[bool, str]:
    """Validate papercut fields against anti-slop and prohibited-path guardrails."""
    clean_title = str(title or "").strip()
    if not clean_title:
        return False, "Papercut 'title' must be non-empty."

    clean_repo = _normalize_repo(repo)
    if not clean_repo:
        return False, "Papercut 'repo' must be non-empty."

    if target_files is None:
        return False, "Papercut 'target_files' must be a non-empty list of file paths."
    if isinstance(target_files, str):
        raw_list = [p.strip() for p in target_files.split(",") if p.strip()]
    elif isinstance(target_files, (list, tuple, set)):
        raw_list = [str(p).strip() for p in target_files if str(p).strip()]
    else:
        return False, "Papercut 'target_files' must be a list of file paths."

    if not raw_list:
        return False, "Papercut 'target_files' must contain at least one file path."

    for raw_path in raw_list:
        prohibited_reason = _is_prohibited_path(raw_path)
        if prohibited_reason:
            return False, prohibited_reason

    clean_symptom = str(symptom or "").strip()
    if len(clean_symptom) < MIN_SYMPTOM_CHARS:
        return False, f"Papercut 'symptom' must be at least {MIN_SYMPTOM_CHARS} characters."

    clean_evidence = str(evidence or "").strip()
    if not clean_evidence:
        return False, "Papercut 'evidence' must be non-empty observed evidence."

    clean_severity = str(severity or "low").strip().lower()
    if clean_severity not in VALID_SEVERITIES:
        return False, f"Invalid severity '{severity}'; expected one of {', '.join(VALID_SEVERITIES)}."

    clean_filed_by = str(filed_by or "").strip().lower()
    if not clean_filed_by:
        return False, "Papercut 'filed_by' must be non-empty."

    slop_reason = _is_speculative_or_style_only(clean_title, clean_symptom)
    if slop_reason:
        return False, slop_reason

    return True, "Valid papercut."


def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """Convert a SQLite papercut row into a plain dictionary with decoded `target_files`."""
    d = dict(row)
    try:
        parsed_files = json.loads(d.get("target_files_json") or "[]")
        d["target_files"] = parsed_files if isinstance(parsed_files, list) else []
    except (json.JSONDecodeError, TypeError):
        d["target_files"] = []
    return d


def file_papercut(
    title: str,
    repo: str,
    target_files: list[str] | tuple[str, ...] | str,
    symptom: str,
    evidence: str,
    severity: str = "low",
    filed_by: str = "zero",
    db_path: Path | str = FORGE_DB_PATH,
) -> dict[str, Any]:
    """Validate, fingerprint, deduplicate, and file a papercut bug into SQLite."""
    valid, reason = validate_papercut(
        title=title,
        repo=repo,
        target_files=target_files,
        symptom=symptom,
        evidence=evidence,
        severity=severity,
        filed_by=filed_by,
    )
    if not valid:
        raise ValueError(reason)

    init_papercuts_db(db_path)

    clean_title = str(title).strip()
    norm_repo = _normalize_repo(repo)
    norm_files = _coerce_target_files(target_files)
    clean_symptom = str(symptom).strip()
    clean_evidence = str(evidence).strip()
    clean_severity = str(severity or "low").strip().lower()
    clean_filed_by = str(filed_by or "zero").strip().lower()
    fp = compute_fingerprint(norm_repo, norm_files, clean_symptom)

    placeholders = ",".join("?" for _ in ACTIVE_DEDUPE_STATUSES)
    with get_db_connection(db_path) as conn:
        existing = conn.execute(
            f"""
            SELECT * FROM papercuts
            WHERE fingerprint = ? AND status IN ({placeholders})
            ORDER BY created_at ASC
            LIMIT 1
            """,
            (fp, *ACTIVE_DEDUPE_STATUSES),
        ).fetchone()

        if existing is not None:
            existing_dict = _row_to_dict(existing)
            return {
                "ok": True,
                "id": existing_dict["id"],
                "fingerprint": fp,
                "status": existing_dict["status"],
                "deduped": True,
                "papercut": existing_dict,
            }

        now = time.time()
        pc_id = f"pc-{int(now)}-{secrets.token_hex(3)}"
        conn.execute(
            """
            INSERT INTO papercuts (
                id, fingerprint, title, repo, target_files_json,
                symptom, evidence, severity, filed_by, status,
                attempts, build_id, resolution_note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, NULL, NULL, ?, ?)
            """,
            (
                pc_id,
                fp,
                clean_title,
                norm_repo,
                json.dumps(norm_files),
                clean_symptom,
                clean_evidence,
                clean_severity,
                clean_filed_by,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM papercuts WHERE id = ?", (pc_id,)).fetchone()

    row_dict = _row_to_dict(row)
    return {
        "ok": True,
        "id": pc_id,
        "fingerprint": fp,
        "status": "open",
        "deduped": False,
        "papercut": row_dict,
    }


def list_papercuts(
    status: str | None = None,
    repo: str | None = None,
    limit: int | None = None,
    db_path: Path | str = FORGE_DB_PATH,
) -> list[dict[str, Any]]:
    """List papercuts filtered by optional status/repo, ordered by severity then created_at."""
    init_papercuts_db(db_path)

    clauses: list[str] = []
    params: list[Any] = []
    if status and str(status).strip().lower() != "all":
        clauses.append("status = ?")
        params.append(str(status).strip().lower())
    if repo:
        clauses.append("repo = ?")
        params.append(_normalize_repo(repo))

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit_sql = ""
    if limit is not None and int(limit) > 0:
        limit_sql = "LIMIT ?"
        params.append(int(limit))

    sql = f"""
        SELECT * FROM papercuts
        {where_sql}
        ORDER BY
            CASE severity
                WHEN 'critical' THEN 0
                WHEN 'high' THEN 1
                WHEN 'medium' THEN 2
                WHEN 'low' THEN 3
                ELSE 4
            END ASC,
            created_at ASC
        {limit_sql}
    """

    with get_db_connection(db_path) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [_row_to_dict(r) for r in rows]


def resolve_papercut(
    papercut_id: str,
    status: str = "fixed",
    resolution_note: str = "",
    db_path: Path | str = FORGE_DB_PATH,
) -> dict[str, Any]:
    """Manually update a papercut's status and resolution_note."""
    clean_id = str(papercut_id or "").strip()
    if not clean_id:
        raise ValueError("Papercut ID must be non-empty.")

    clean_status = str(status or "fixed").strip().lower()
    if clean_status not in VALID_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {', '.join(VALID_STATUSES)}.")

    init_papercuts_db(db_path)
    now = time.time()
    clean_note = str(resolution_note or "").strip()

    with get_db_connection(db_path) as conn:
        existing = conn.execute("SELECT * FROM papercuts WHERE id = ?", (clean_id,)).fetchone()
        if existing is None:
            raise ValueError(f"Papercut '{clean_id}' not found.")

        conn.execute(
            """
            UPDATE papercuts
            SET status = ?,
                resolution_note = ?,
                build_id = CASE WHEN ? = 'open' THEN NULL ELSE build_id END,
                updated_at = ?
            WHERE id = ?
            """,
            (clean_status, clean_note or existing["resolution_note"], clean_status, now, clean_id),
        )
        updated = conn.execute("SELECT * FROM papercuts WHERE id = ?", (clean_id,)).fetchone()

    row_dict = _row_to_dict(updated)
    return {
        "ok": True,
        "id": clean_id,
        "status": row_dict["status"],
        "resolution_note": row_dict.get("resolution_note") or "",
        "papercut": row_dict,
    }


def reconcile_papercut_builds(db_path: Path | str = FORGE_DB_PATH) -> dict[str, int]:
    """Sync queued/in_progress papercuts against `forge_builds` terminal/running states.

    Attempts are incremented strictly at enqueue time (never here), so checking
    `attempts < MAX_PAPERCUT_ATTEMPTS` on failure grants 2 full attempts before
    marking `needs_human` and keeps repeated calls idempotent.
    """
    init_papercuts_db(db_path)
    stats = {
        "checked": 0,
        "in_progress": 0,
        "fixed": 0,
        "reopened": 0,
        "needs_human": 0,
    }

    with get_db_connection(db_path) as conn:
        active_rows = conn.execute(
            "SELECT * FROM papercuts WHERE status IN ('queued', 'in_progress')"
        ).fetchall()
        stats["checked"] = len(active_rows)
        if not active_rows:
            return stats

        has_builds_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forge_builds'"
        ).fetchone()
        if has_builds_tbl is None:
            return stats

        now = time.time()
        for row in active_rows:
            build_id = row["build_id"]
            if not build_id:
                continue
            build = conn.execute(
                "SELECT id, status FROM forge_builds WHERE id = ?",
                (build_id,),
            ).fetchone()
            if build is None:
                continue

            b_status = str(build["status"] or "").strip().lower()
            pc_id = row["id"]
            attempts = int(row["attempts"] or 0)

            if b_status in ("completed", "merged"):
                conn.execute(
                    """
                    UPDATE papercuts
                    SET status = 'fixed',
                        resolution_note = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (f"Fixed by FORGE build {build_id}", now, pc_id),
                )
                stats["fixed"] += 1
            elif b_status in ("failed", "cancelled", "aborted"):
                if attempts < MAX_PAPERCUT_ATTEMPTS:
                    conn.execute(
                        """
                        UPDATE papercuts
                        SET status = 'open',
                            build_id = NULL,
                            resolution_note = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            f"Build {build_id} {b_status} (attempt {attempts}/{MAX_PAPERCUT_ATTEMPTS}); re-opened",
                            now,
                            pc_id,
                        ),
                    )
                    stats["reopened"] += 1
                else:
                    conn.execute(
                        """
                        UPDATE papercuts
                        SET status = 'needs_human',
                            resolution_note = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            f"Build {build_id} {b_status} after {attempts} attempts; needs_human",
                            now,
                            pc_id,
                        ),
                    )
                    stats["needs_human"] += 1
            elif b_status == "running" and row["status"] == "queued":
                conn.execute(
                    """
                    UPDATE papercuts
                    SET status = 'in_progress',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, pc_id),
                )
                stats["in_progress"] += 1

    return stats


def get_quota_remaining_pct() -> float | None:
    """Return minimum remaining Gemini quota percentage from local telemetry, or None if unavailable."""
    try:
        latest = get_latest_quota()
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
        return None
    if not isinstance(latest, dict) or not latest:
        return None

    candidates: list[float] = []
    for bucket_id in ("gemini-weekly", "gemini-5h"):
        bucket = latest.get(bucket_id)
        if not isinstance(bucket, dict):
            continue
        rem_pct = bucket.get("remaining_pct")
        if rem_pct is not None:
            try:
                candidates.append(float(rem_pct))
                continue
            except (TypeError, ValueError):
                pass
        rem_frac = bucket.get("remaining_fraction")
        if rem_frac is not None:
            try:
                candidates.append(round(float(rem_frac) * 100.0, 2))
            except (TypeError, ValueError):
                pass

    return min(candidates) if candidates else None


def _build_drain_forge_plan(
    batch: list[dict[str, Any]],
    target_repo: str,
    origin_channel_id: int,
) -> dict[str, Any]:
    """Construct a valid serialized ForgePlan dictionary for a batch of same-repo papercuts."""
    n = len(batch)
    chunks: list[dict[str, Any]] = []
    seen_files: dict[str, int] = {}

    for idx, pc in enumerate(batch):
        target_files = list(pc.get("target_files") or [])
        instr = (
            f"Papercut ID: {pc['id']}\n"
            f"Severity: {pc.get('severity', 'low')}\n"
            f"Symptom: {pc['symptom']}\n"
            f"Observed Evidence: {pc['evidence']}\n"
            "Fix strictly within the listed target_files and verify with scoped tests."
        )
        chunk_title = f"Fix {pc['id']}: {pc['title']}"
        if len(chunk_title) > 120:
            chunk_title = chunk_title[:117] + "..."

        depends_on: list[int] = []
        for tf in target_files:
            if tf in seen_files and seen_files[tf] not in depends_on:
                depends_on.append(seen_files[tf])
            seen_files[tf] = idx

        chunk: dict[str, Any] = {
            "title": chunk_title,
            "repo": target_repo,
            "target_files": target_files,
            "instructions": instr,
        }
        if depends_on:
            chunk["depends_on"] = sorted(depends_on)
        chunks.append(chunk)

    return {
        "id": f"fg-{int(time.time())}-pc-{secrets.token_hex(3)}",
        "title": f"Papercut Drain ({n} fix{'es' if n != 1 else ''})",
        "objective": (
            f"Resolve {n} queued papercut bug{'s' if n != 1 else ''} in {target_repo}: "
            + ", ".join(p["id"] for p in batch)
        ),
        "repo": target_repo,
        "origin_channel_id": int(origin_channel_id),
        "serialize_repo": True,
        "created_by": "zero",
        "context_fact_sheet": [
            f"Automated papercut drain for repository {target_repo} ({n} verified bug{'s' if n != 1 else ''}).",
            "Each chunk maps 1:1 to a filed papercut with observed evidence and bounded target_files.",
            "Keep changes minimal and scoped; do not refactor unrelated code.",
        ],
        "chunks": chunks,
    }


def run_papercut_drain(
    max_items: int = 3,
    min_quota_pct: float = 20.0,
    dry_run: bool = False,
    force: bool = False,
    db_path: Path | str = FORGE_DB_PATH,
    origin_channel_id: int = ZERO_OPS_CHANNEL_ID,
) -> tuple[bool, str, dict[str, Any]]:
    """Reconcile prior builds and quietly drain up to `max_items` open papercuts into FORGE."""
    init_papercuts_db(db_path)
    reconciled = reconcile_papercut_builds(db_path=db_path)

    open_items = list_papercuts(status="open", db_path=db_path)
    if not open_items:
        return True, "", {"drained": 0, "reconciled": reconciled}

    if not force:
        active_builds = has_active_forge_builds(db_path=db_path)
        if active_builds:
            return (
                True,
                "",
                {
                    "drained": 0,
                    "deferred": "active_builds",
                    "active_builds": active_builds,
                    "reconciled": reconciled,
                },
            )

        quota_pct = get_quota_remaining_pct()
        if quota_pct is not None and quota_pct < float(min_quota_pct):
            return (
                True,
                "",
                {
                    "drained": 0,
                    "deferred": "low_quota",
                    "quota_remaining_pct": quota_pct,
                    "min_quota_pct": float(min_quota_pct),
                    "reconciled": reconciled,
                },
            )

    cap = max(1, int(max_items))
    target_repo = open_items[0]["repo"]
    batch = [item for item in open_items if item["repo"] == target_repo][:cap]
    papercut_ids = [item["id"] for item in batch]

    plan = _build_drain_forge_plan(
        batch=batch,
        target_repo=target_repo,
        origin_channel_id=origin_channel_id,
    )

    if dry_run:
        report = (
            f"[DRY-RUN] Would drain {len(batch)} papercut(s) for `{target_repo}`: "
            + ", ".join(papercut_ids)
        )
        return (
            True,
            report,
            {
                "drained": 0,
                "dry_run": True,
                "would_drain": len(batch),
                "repo": target_repo,
                "papercut_ids": papercut_ids,
                "plan": plan,
                "reconciled": reconciled,
            },
        )

    init_forge_db(db_path)
    should_post_widget = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
    try:
        enqueue_res = enqueue_build(
            plan,
            db_path=db_path,
            post_widget=should_post_widget,
            serialize_repo=True,
        )
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
        return (
            False,
            f"⚠️ Papercut drain failed to enqueue build for `{target_repo}`: {exc}",
            {
                "drained": 0,
                "error": str(exc),
                "repo": target_repo,
                "papercut_ids": papercut_ids,
                "reconciled": reconciled,
            },
        )

    build_id = str(enqueue_res.get("build_id") or "").strip() if isinstance(enqueue_res, dict) else ""
    if not isinstance(enqueue_res, dict) or not enqueue_res.get("ok") or not build_id:
        return (
            False,
            f"⚠️ Papercut drain received unexpected enqueue response for `{target_repo}`.",
            {
                "drained": 0,
                "error": "enqueue_build did not return an active build_id",
                "enqueue_response": enqueue_res,
                "repo": target_repo,
                "papercut_ids": papercut_ids,
                "reconciled": reconciled,
            },
        )

    now = time.time()
    with get_db_connection(db_path) as conn:
        for pc_id in papercut_ids:
            conn.execute(
                """
                UPDATE papercuts
                SET status = 'queued',
                    build_id = ?,
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE id = ? AND status = 'open'
                """,
                (build_id, now, pc_id),
            )

    report = (
        f"🩹 Drained {len(batch)} papercut(s) for `{target_repo}` into FORGE build `{build_id}`: "
        + ", ".join(papercut_ids)
    )
    return (
        True,
        report,
        {
            "drained": len(batch),
            "build_id": build_id,
            "repo": target_repo,
            "papercut_ids": papercut_ids,
            "reconciled": reconciled,
        },
    )


def _format_papercut_list(items: list[dict[str, Any]]) -> str:
    """Format papercuts concisely for CLI display."""
    if not items:
        return "No papercuts found."
    lines: list[str] = []
    for item in items:
        files = ", ".join(item.get("target_files") or [])
        build_str = f" build={item['build_id']}" if item.get("build_id") else ""
        lines.append(
            f"[{item['status']}] {item['id']} ({item['severity']}) {item['title']} "
            f"| repo={item['repo']} | files=[{files}] | attempts={item['attempts']}{build_str}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint supporting `file`, `list`, `resolve`, and `drain` subcommands."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db-path",
        default=argparse.SUPPRESS,
        help="Path to SQLite database (defaults to FORGE_DB_PATH)",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON output",
    )

    parser = argparse.ArgumentParser(
        description="Manage the deduplicated papercut bug queue and auto-drain.",
    )
    parser.add_argument("--db-path", default=str(FORGE_DB_PATH), help="Path to SQLite database")
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output")

    sub = parser.add_subparsers(dest="command", required=True)

    p_file = sub.add_parser("file", parents=[common], help="File a verified papercut bug")
    p_file.add_argument("--title", required=True, help="Short bug title")
    p_file.add_argument("--repo", default="/workspace", help="Repository path (default: /workspace)")
    p_file.add_argument(
        "--files",
        "--target-files",
        dest="target_files",
        nargs="+",
        required=True,
        help="Target file paths (space or comma separated)",
    )
    p_file.add_argument("--symptom", required=True, help="Concrete symptom (>=15 chars)")
    p_file.add_argument("--evidence", required=True, help="Observed error/log/test evidence")
    p_file.add_argument("--severity", default="low", choices=list(VALID_SEVERITIES))
    p_file.add_argument("--filed-by", default="zero", help="Filing agent/user identifier")

    p_list = sub.add_parser("list", parents=[common], help="List papercuts")
    p_list.add_argument("--status", default=None, help="Filter by status (or 'all')")
    p_list.add_argument("--repo", default=None, help="Filter by repo path")
    p_list.add_argument("--limit", type=int, default=None, help="Max rows to return")

    p_resolve = sub.add_parser("resolve", parents=[common], help="Resolve or update papercut status")
    p_resolve.add_argument("papercut_id", help="Papercut ID (e.g. pc-...)")
    p_resolve.add_argument("--status", default="fixed", choices=list(VALID_STATUSES))
    p_resolve.add_argument("--note", "--resolution-note", dest="note", default="", help="Resolution note")

    p_drain = sub.add_parser("drain", parents=[common], help="Drain open papercuts into a FORGE build")
    p_drain.add_argument("--max-items", type=int, default=3, help="Max papercuts per batch (default: 3)")
    p_drain.add_argument("--min-quota-pct", type=float, default=20.0, help="Minimum Gemini quota %% (default: 20.0)")
    p_drain.add_argument("--dry-run", action="store_true", help="Build plan without enqueueing or mutating DB")
    p_drain.add_argument("--force", action="store_true", help="Bypass active-build and quota checks")
    p_drain.add_argument("--quiet", action="store_true", help="Suppress empty report output")
    p_drain.add_argument("--origin-channel-id", type=int, default=ZERO_OPS_CHANNEL_ID)

    args = parser.parse_args(argv)
    db_path = Path(args.db_path)

    if args.command == "file":
        flat_files: list[str] = []
        for entry in args.target_files:
            flat_files.extend([part.strip() for part in str(entry).split(",") if part.strip()])
        try:
            res = file_papercut(
                title=args.title,
                repo=args.repo,
                target_files=flat_files,
                symptom=args.symptom,
                evidence=args.evidence,
                severity=args.severity,
                filed_by=args.filed_by,
                db_path=db_path,
            )
        except ValueError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(res, indent=2))
        else:
            tag = "DEDUPED" if res["deduped"] else "FILED"
            print(f"[{tag}] {res['id']} (status={res['status']}, fingerprint={res['fingerprint'][:12]})")
        return 0

    if args.command == "list":
        items = list_papercuts(
            status=args.status,
            repo=args.repo,
            limit=args.limit,
            db_path=db_path,
        )
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            print(_format_papercut_list(items))
        return 0

    if args.command == "resolve":
        try:
            res = resolve_papercut(
                papercut_id=args.papercut_id,
                status=args.status,
                resolution_note=args.note,
                db_path=db_path,
            )
        except ValueError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Resolved {res['id']} -> {res['status']}")
        return 0

    if args.command == "drain":
        ok, report, details = run_papercut_drain(
            max_items=args.max_items,
            min_quota_pct=args.min_quota_pct,
            dry_run=args.dry_run,
            force=args.force,
            db_path=db_path,
            origin_channel_id=args.origin_channel_id,
        )
        if args.json:
            print(json.dumps({"ok": ok, "report": report, "details": details}, indent=2))
        elif report:
            print(report)
        elif not args.quiet:
            print("No papercuts drained.")
        return 0 if ok else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
