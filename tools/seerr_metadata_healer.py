#!/usr/bin/env python3
"""Daily Seerr Metadata Self-Healer Sidecar.

Detects and auto-reconciles stale zero-request TVDB/TMDB collisions in Seerr
(e.g., TMDB show merges causing `SQLITE_CONSTRAINT: UNIQUE constraint failed:
media.tvdbId` during Plex scans) via a single batched base64 SSH runner on
Host 1.

Safety invariants:
- Opens Seerr's SQLite database strictly in read-only URI mode (`file:...?mode=ro`,
  timeout=3s) and NEVER mutates SQLite directly.
- NEVER deletes any media row that has one or more rows in `media_request`.
- Uses Seerr's local REST API (`DELETE /api/v1/media/{id}`) for removal and
  triggers `POST /api/v1/settings/jobs/plex-full-scan/run` once if >= 1 row was
  deleted.
- Persists previously reported un-healable `No show returned from API for ID <tvdbId>`
  entries in `/workspace/data/seerr_metadata_healer_state.json` to avoid daily spam.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import posixpath
import sys
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
for _path in [_PROJECT_ROOT, str(Path(__file__).resolve().parent)]:
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from tools.nas_config import HOST_1_IP, HOST_1_NVME_DOCKER_ROOT, run_ssh
except ImportError:
    from nas_config import HOST_1_IP, HOST_1_NVME_DOCKER_ROOT, run_ssh

if sys.path[0] != _PROJECT_ROOT:
    sys.path.insert(0, _PROJECT_ROOT)

logger = logging.getLogger(__name__)

NOMINAL_MESSAGE = "(nominal - 0 Seerr metadata issues)"
DEFAULT_STATE_FILE = Path("/workspace/data/seerr_metadata_healer_state.json")
SEERR_LOCAL_BASE_URL = "http://127.0.0.1:5055"
DEFAULT_SSH_TIMEOUT = 90
DEFAULT_API_TIMEOUT = 15
DEFAULT_MAX_LOG_FILES = 3
DEFAULT_MAX_LOG_BYTES = 524_288
DEFAULT_MAX_CANDIDATES = 200
_JSON_MARKER = "__SEERR_HEALER_JSON__:"


def _default_seerr_dir() -> str:
    return posixpath.join(HOST_1_NVME_DOCKER_ROOT, "appdata", "seerr")


def _load_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {"reported_unmapped_tvdb_ids": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            reported = data.get("reported_unmapped_tvdb_ids")
            if not isinstance(reported, dict):
                data["reported_unmapped_tvdb_ids"] = {}
            return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Failed to load Seerr metadata healer state %s: %s", state_file, exc)
    return {"reported_unmapped_tvdb_ids": {}}


def _save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_name(
        f"{state_file.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    try:
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(state_file)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def build_remote_runner_script(
    *,
    seerr_dir: str,
    dry_run: bool = False,
    seerr_base_url: str = SEERR_LOCAL_BASE_URL,
    api_timeout: int = DEFAULT_API_TIMEOUT,
    max_log_files: int = DEFAULT_MAX_LOG_FILES,
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> str:
    """Build the self-contained stdlib-only Python script executed on Host 1 via SSH."""
    config_json = json.dumps(
        {
            "seerr_dir": seerr_dir,
            "dry_run": bool(dry_run),
            "seerr_base_url": seerr_base_url.rstrip("/"),
            "api_timeout": int(api_timeout),
            "max_log_files": int(max_log_files),
            "max_log_bytes": int(max_log_bytes),
            "max_candidates": int(max_candidates),
            "marker": _JSON_MARKER,
        }
    )

    body = r'''
import glob
import json
import os
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request

CFG = json.loads(__CONFIG_JSON__)
SEERR_DIR = CFG["seerr_dir"]
DRY_RUN = bool(CFG["dry_run"])
BASE_URL = CFG["seerr_base_url"]
API_TIMEOUT = int(CFG["api_timeout"])
MAX_LOG_FILES = int(CFG["max_log_files"])
MAX_LOG_BYTES = int(CFG["max_log_bytes"])
MAX_CANDIDATES = int(CFG["max_candidates"])
MARKER = CFG["marker"]


def _emit(payload):
    print(MARKER + json.dumps(payload, sort_keys=True))


def _coerce_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(str(val).strip())
    except (ValueError, TypeError):
        return None


def _read_api_key(seerr_dir):
    settings_path = os.path.join(seerr_dir, "settings.json")
    if not os.path.isfile(settings_path):
        return None, f"Seerr settings.json not found at {settings_path}"
    try:
        with open(settings_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        api_key = str((data.get("main") or {}).get("apiKey") or "").strip()
        if not api_key:
            return None, "Seerr settings.json is missing main.apiKey"
        return api_key, None
    except Exception as exc:
        return None, f"Failed reading Seerr settings.json: {exc}"


def _parse_recent_logs(seerr_dir):
    logs_dir = os.path.join(seerr_dir, "logs")
    unique_collisions = []
    missing_show_map = {}

    if not os.path.isdir(logs_dir):
        return unique_collisions, missing_show_map

    candidates = glob.glob(os.path.join(logs_dir, "seerr*.log"))
    candidates.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)

    re_unique = re.compile(
        r"SQLITE_CONSTRAINT\s*:\s*UNIQUE\s+constraint\s+failed\s*:\s*media\.tvdbId",
        re.IGNORECASE,
    )
    re_missing_show = re.compile(
        r"No\s+show\s+returned\s+from\s+API\s+for\s+ID\s+(\d+)",
        re.IGNORECASE,
    )
    re_tvdb_hint = re.compile(r"(?:tvdb://|\"tvdbId\"\s*:\s*|tvdbId[=:]\s*)(\d+)", re.IGNORECASE)
    re_tmdb_hint = re.compile(r"(?:tmdb://|\"tmdbId\"\s*:\s*|tmdbId[=:]\s*)(\d+)", re.IGNORECASE)
    re_title_hint = re.compile(r"(?:\"title\"\s*:\s*\"([^\"]+)\"|title[=:]\s*['\"]([^'\"]+)['\"])", re.IGNORECASE)

    seen_collision_keys = set()

    for path in candidates[:MAX_LOG_FILES]:
        try:
            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                if size > MAX_LOG_BYTES:
                    fh.seek(size - MAX_LOG_BYTES)
                raw_text = fh.read().decode("utf-8", errors="replace")
        except Exception:
            continue

        lines = raw_text.splitlines()
        for idx, line in enumerate(lines):
            is_error_line = "[error]" in line.lower()
            parsed_msg = line
            if not is_error_line and line.lstrip().startswith("{"):
                try:
                    obj = json.loads(line)
                    if str(obj.get("level", "")).lower() == "error":
                        is_error_line = True
                        parsed_msg = json.dumps(obj)
                except Exception:
                    pass
            if not is_error_line:
                continue

            if re_unique.search(parsed_msg):
                context_window = "\n".join(lines[max(0, idx - 2) : min(len(lines), idx + 3)])
                m_tvdb = re_tvdb_hint.search(parsed_msg) or re_tvdb_hint.search(context_window)
                m_tmdb = re_tmdb_hint.search(parsed_msg) or re_tmdb_hint.search(context_window)
                m_title = re_title_hint.search(parsed_msg) or re_title_hint.search(context_window)
                tvdb_id = _coerce_int(m_tvdb.group(1)) if m_tvdb else None
                tmdb_id = _coerce_int(m_tmdb.group(1)) if m_tmdb else None
                title = (m_title.group(1) or m_title.group(2)).strip() if m_title else None
                dedupe_key = (tvdb_id, tmdb_id, title or parsed_msg[:120])
                if dedupe_key not in seen_collision_keys:
                    seen_collision_keys.add(dedupe_key)
                    unique_collisions.append(
                        {
                            "tvdb_id": tvdb_id,
                            "tmdb_id": tmdb_id,
                            "title": title,
                            "sample": parsed_msg[:260],
                            "log_file": os.path.basename(path),
                        }
                    )

            m_miss = re_missing_show.search(parsed_msg)
            if m_miss:
                tvdb_id = _coerce_int(m_miss.group(1))
                if tvdb_id is not None and str(tvdb_id) not in missing_show_map:
                    missing_show_map[str(tvdb_id)] = {
                        "tvdb_id": tvdb_id,
                        "sample": parsed_msg[:260],
                        "log_file": os.path.basename(path),
                    }

    return unique_collisions, missing_show_map


def _query_db_candidates(seerr_dir, collision_tvdb_ids):
    db_path = os.path.join(seerr_dir, "db", "db.sqlite3")
    if not os.path.isfile(db_path):
        return None, None, f"Seerr SQLite DB not found at {db_path}"

    db_uri = "file:" + urllib.parse.quote(db_path, safe="/") + "?mode=ro"
    conn = None
    try:
        conn = sqlite3.connect(db_uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        # Detect media_request foreign key column name defensively (default mediaId)
        req_cols = {
            row["name"] for row in cur.execute("PRAGMA table_info(media_request)").fetchall()
        }
        fk_col = "mediaId" if "mediaId" in req_cols else ("media_id" if "media_id" in req_cols else "mediaId")

        # 1. Zero-request unlinked TV rows (ratingKey IS NULL and request_count == 0)
        zero_req_rows = cur.execute(
            f"""
            SELECT m.id, m.tmdbId, m.tvdbId, m.ratingKey, m.status,
                   COUNT(r.id) AS request_count
            FROM media m
            LEFT JOIN media_request r ON r.{fk_col} = m.id
            WHERE m.mediaType = 'tv'
              AND m.tvdbId IS NOT NULL
              AND m.tmdbId IS NOT NULL
              AND (m.ratingKey IS NULL OR TRIM(CAST(m.ratingKey AS TEXT)) = '')
            GROUP BY m.id
            HAVING COUNT(r.id) = 0
            ORDER BY m.id ASC
            """
        ).fetchall()

        candidates_by_id = {}
        for r in zero_req_rows:
            row_dict = {
                "id": int(r["id"]),
                "tmdb_id": _coerce_int(r["tmdbId"]),
                "tvdb_id": _coerce_int(r["tvdbId"]),
                "rating_key": r["ratingKey"],
                "status": r["status"],
                "request_count": int(r["request_count"]),
                "from_collision_log": False,
            }
            if row_dict["tmdb_id"] is not None and row_dict["tvdb_id"] is not None:
                candidates_by_id[row_dict["id"]] = row_dict

        # 2. Any TV rows matching tvdbIds seen in UNIQUE constraint collision logs
        colliding_with_requests = []
        if collision_tvdb_ids:
            placeholders = ",".join("?" for _ in collision_tvdb_ids)
            coll_rows = cur.execute(
                f"""
                SELECT m.id, m.tmdbId, m.tvdbId, m.ratingKey, m.status,
                       COUNT(r.id) AS request_count
                FROM media m
                LEFT JOIN media_request r ON r.{fk_col} = m.id
                WHERE m.mediaType = 'tv'
                  AND m.tvdbId IN ({placeholders})
                GROUP BY m.id
                ORDER BY m.id ASC
                """,
                list(collision_tvdb_ids),
            ).fetchall()
            for r in coll_rows:
                row_dict = {
                    "id": int(r["id"]),
                    "tmdb_id": _coerce_int(r["tmdbId"]),
                    "tvdb_id": _coerce_int(r["tvdbId"]),
                    "rating_key": r["ratingKey"],
                    "status": r["status"],
                    "request_count": int(r["request_count"]),
                    "from_collision_log": True,
                }
                if row_dict["request_count"] > 0:
                    colliding_with_requests.append(row_dict)
                elif row_dict["tmdb_id"] is not None and row_dict["tvdb_id"] is not None:
                    candidates_by_id[row_dict["id"]] = row_dict

        # Prioritize collision-matched rows first, then ascending media.id
        candidates = sorted(
            candidates_by_id.values(),
            key=lambda item: (0 if item["from_collision_log"] else 1, item["id"]),
        )
        return candidates[:MAX_CANDIDATES], colliding_with_requests, None
    except Exception as exc:
        return None, None, f"Failed querying Seerr SQLite DB read-only: {exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _seerr_request(method, path, api_key):
    url = BASE_URL + path
    req = urllib.request.Request(
        url,
        method=method,
        headers={
            "X-Api-Key": api_key,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = None
            if raw.strip():
                try:
                    data = json.loads(raw)
                except Exception:
                    data = raw
            return int(resp.status), data, None
    except urllib.error.HTTPError as http_err:
        raw = ""
        try:
            raw = http_err.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(http_err.code), raw[:200], f"HTTP {http_err.code}"
    except Exception as exc:
        return 0, None, str(exc)


def main():
    result = {
        "ok": True,
        "dry_run": DRY_RUN,
        "error": None,
        "candidates_checked": 0,
        "stale_candidates": [],
        "healed": [],
        "would_delete": [],
        "skipped_with_requests": [],
        "unique_collisions_in_logs": [],
        "missing_show_tvdb_ids": [],
        "plex_scan_triggered": False,
        "plex_scan_error": None,
        "api_errors": [],
        "delete_errors": [],
    }

    api_key, key_err = _read_api_key(SEERR_DIR)
    if key_err:
        result["ok"] = False
        result["error"] = key_err
        _emit(result)
        return

    unique_collisions, missing_show_map = _parse_recent_logs(SEERR_DIR)
    result["unique_collisions_in_logs"] = unique_collisions
    result["missing_show_tvdb_ids"] = sorted(
        missing_show_map.values(), key=lambda x: x["tvdb_id"]
    )

    collision_tvdb_ids = sorted(
        {c["tvdb_id"] for c in unique_collisions if c.get("tvdb_id") is not None}
    )

    candidates, colliding_with_requests, db_err = _query_db_candidates(
        SEERR_DIR, collision_tvdb_ids
    )
    if db_err:
        result["ok"] = False
        result["error"] = db_err
        _emit(result)
        return

    # Check colliding rows that HAVE requests via REST API to confirm mismatch before flagging
    for row in colliding_with_requests:
        tmdb_id = row.get("tmdb_id")
        stored_tvdb = row.get("tvdb_id")
        live_tvdb = None
        show_name = None
        mismatch = True
        if tmdb_id is not None:
            status_code, data, err = _seerr_request("GET", f"/api/v1/tv/{tmdb_id}", api_key)
            if status_code == 200 and isinstance(data, dict):
                ext = data.get("externalIds") or {}
                live_tvdb = _coerce_int(ext.get("tvdbId"))
                show_name = data.get("name") or data.get("originalName")
                mismatch = live_tvdb != stored_tvdb
        if mismatch:
            result["skipped_with_requests"].append(
                {
                    "id": row["id"],
                    "tmdb_id": tmdb_id,
                    "stored_tvdb_id": stored_tvdb,
                    "live_tvdb_id": live_tvdb,
                    "request_count": row["request_count"],
                    "title": show_name or f"tmdb:{tmdb_id}",
                    "reason": "Has existing media_request row(s); skipped auto-delete for safety",
                }
            )

    # Check zero-request candidates against Seerr REST API
    for row in candidates:
        # Defense-in-depth safety check: never touch rows with requests
        if int(row.get("request_count", 0)) != 0:
            result["skipped_with_requests"].append(
                {
                    "id": row["id"],
                    "tmdb_id": row["tmdb_id"],
                    "stored_tvdb_id": row["tvdb_id"],
                    "live_tvdb_id": None,
                    "request_count": row["request_count"],
                    "title": f"tmdb:{row['tmdb_id']}",
                    "reason": "Has existing media_request row(s); skipped auto-delete for safety",
                }
            )
            continue

        tmdb_id = row["tmdb_id"]
        stored_tvdb = row["tvdb_id"]
        result["candidates_checked"] += 1

        status_code, data, err = _seerr_request("GET", f"/api/v1/tv/{tmdb_id}", api_key)
        if status_code == 200 and isinstance(data, dict):
            ext = data.get("externalIds") or {}
            live_tvdb = _coerce_int(ext.get("tvdbId"))
            show_name = data.get("name") or data.get("originalName") or f"tmdb:{tmdb_id}"
            if live_tvdb != stored_tvdb:
                stale_entry = {
                    "id": row["id"],
                    "tmdb_id": tmdb_id,
                    "stored_tvdb_id": stored_tvdb,
                    "live_tvdb_id": live_tvdb,
                    "title": show_name,
                    "request_count": 0,
                    "reason": (
                        f"TMDB {tmdb_id} ({show_name}) externalIds.tvdbId={live_tvdb} "
                        f"!= stored tvdbId={stored_tvdb}"
                    ),
                }
                result["stale_candidates"].append(stale_entry)
        elif status_code == 404:
            stale_entry = {
                "id": row["id"],
                "tmdb_id": tmdb_id,
                "stored_tvdb_id": stored_tvdb,
                "live_tvdb_id": None,
                "title": f"tmdb:{tmdb_id}",
                "request_count": 0,
                "reason": f"TMDB {tmdb_id} returned HTTP 404 from Seerr API (removed/merged)",
            }
            result["stale_candidates"].append(stale_entry)
        else:
            result["api_errors"].append(
                {
                    "id": row["id"],
                    "tmdb_id": tmdb_id,
                    "status_code": status_code,
                    "error": err or "Unexpected Seerr API response",
                }
            )

    # Reconcile stale zero-request rows unless dry_run
    for entry in result["stale_candidates"]:
        if int(entry.get("request_count", 0)) != 0:
            continue
        if DRY_RUN:
            result["would_delete"].append(entry)
            continue
        del_status, del_data, del_err = _seerr_request(
            "DELETE", f"/api/v1/media/{entry['id']}", api_key
        )
        if del_status in (200, 204):
            result["healed"].append(entry)
        else:
            result["delete_errors"].append(
                {
                    "id": entry["id"],
                    "tmdb_id": entry["tmdb_id"],
                    "status_code": del_status,
                    "error": del_err or str(del_data),
                }
            )

    if not DRY_RUN and len(result["healed"]) >= 1:
        scan_status, scan_data, scan_err = _seerr_request(
            "POST", "/api/v1/settings/jobs/plex-full-scan/run", api_key
        )
        if scan_status in (200, 201, 202, 204):
            result["plex_scan_triggered"] = True
        else:
            result["plex_scan_triggered"] = False
            result["plex_scan_error"] = scan_err or f"HTTP {scan_status}: {scan_data}"

    if result["delete_errors"] or result["plex_scan_error"]:
        result["ok"] = False

    _emit(result)


main()
'''
    return body.replace("__CONFIG_JSON__", repr(config_json))


def _parse_remote_output(stdout: str) -> dict[str, Any] | None:
    """Extract JSON payload emitted after _JSON_MARKER (or bare JSON line)."""
    if not stdout:
        return None
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(_JSON_MARKER):
            return json.loads(stripped[len(_JSON_MARKER) :])
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                continue
    return None


def _format_report(
    *,
    dry_run: bool,
    healed: list[dict[str, Any]],
    would_delete: list[dict[str, Any]],
    skipped_with_requests: list[dict[str, Any]],
    new_unmapped: list[dict[str, Any]],
    plex_scan_triggered: bool,
    plex_scan_error: str | None,
    delete_errors: list[dict[str, Any]],
    api_errors: list[dict[str, Any]],
) -> tuple[bool, str, bool]:
    """Build concise bulleted summary and return (ok, report_text, has_activity)."""
    has_errors = bool(delete_errors or plex_scan_error)
    has_activity = bool(
        healed
        or would_delete
        or skipped_with_requests
        or new_unmapped
        or has_errors
    )
    if not has_activity:
        return True, NOMINAL_MESSAGE, False

    header = (
        "🔍 **Seerr Metadata Self-Healer (Dry Run)**"
        if dry_run
        else ("⚠️ **Seerr Metadata Self-Healer (Partial / Error)**" if has_errors else "🛠️ **Seerr Metadata Self-Healer**")
    )
    lines = [header]

    if healed:
        lines.append(f"- Auto-healed {len(healed)} stale zero-request TV row(s):")
        for item in healed:
            lines.append(
                f"  - Deleted `media.id={item['id']}` (`{item.get('title', 'unknown')}`, "
                f"tmdbId=`{item['tmdb_id']}`, stored tvdbId=`{item['stored_tvdb_id']}` → "
                f"live tvdbId=`{item.get('live_tvdb_id')}`)"
            )
        if plex_scan_triggered:
            lines.append("- Triggered Seerr `plex-full-scan` job: OK")
        elif plex_scan_error:
            lines.append(f"- ⚠️ Failed to trigger `plex-full-scan`: `{plex_scan_error}`")

    if would_delete:
        lines.append(f"- Dry-run detected {len(would_delete)} stale zero-request TV row(s) (no changes made):")
        for item in would_delete:
            lines.append(
                f"  - Would delete `media.id={item['id']}` (`{item.get('title', 'unknown')}`, "
                f"tmdbId=`{item['tmdb_id']}`, stored tvdbId=`{item['stored_tvdb_id']}` → "
                f"live tvdbId=`{item.get('live_tvdb_id')}`)"
            )

    if delete_errors:
        lines.append(f"- ⚠️ Failed to delete {len(delete_errors)} stale row(s):")
        for err in delete_errors:
            lines.append(
                f"  - `media.id={err.get('id')}` (tmdbId=`{err.get('tmdb_id')}`): `{err.get('error')}`"
            )

    if skipped_with_requests:
        lines.append(
            f"- ⚠️ Skipped {len(skipped_with_requests)} colliding TV row(s) with existing `media_request` entries (manual review required):"
        )
        for item in skipped_with_requests:
            lines.append(
                f"  - `media.id={item['id']}` (`{item.get('title', 'unknown')}`, "
                f"tmdbId=`{item.get('tmdb_id')}`, stored tvdbId=`{item.get('stored_tvdb_id')}`, "
                f"requests=`{item.get('request_count')}`)"
            )

    if new_unmapped:
        lines.append(
            "- ℹ️ New un-healable Seerr TVDB gap(s) (`No show returned from API`, suppressed on future runs):"
        )
        for item in new_unmapped:
            lines.append(f"  - `tvdbId={item['tvdb_id']}` (`{item.get('log_file', 'seerr.log')}`)")

    if api_errors and has_errors:
        lines.append(f"- ⚠️ Encountered {len(api_errors)} Seerr API lookup error(s) during scan.")

    ok = not has_errors
    return ok, "\n".join(lines), True


def run_seerr_metadata_healer(
    dry_run: bool = False,
    *,
    state_file: Path | str | None = None,
    host: str | None = None,
    seerr_dir: str | None = None,
    seerr_base_url: str = SEERR_LOCAL_BASE_URL,
    ssh_timeout: int = DEFAULT_SSH_TIMEOUT,
    ssh_runner: Callable[..., tuple[int, str, str]] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Run the Seerr metadata self-healer against Host 1.

    Returns:
        (ok, report, meta)
    """
    target_host = host or HOST_1_IP
    target_seerr_dir = seerr_dir or _default_seerr_dir()
    resolved_state_file = Path(state_file) if state_file is not None else DEFAULT_STATE_FILE
    exec_ssh = ssh_runner or run_ssh

    remote_script = build_remote_runner_script(
        seerr_dir=target_seerr_dir,
        dry_run=dry_run,
        seerr_base_url=seerr_base_url,
    )
    encoded = base64.b64encode(remote_script.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{encoded}').decode('utf-8'))\""

    rc, stdout, stderr = exec_ssh(target_host, remote_cmd, timeout=ssh_timeout)
    if rc != 0:
        err_detail = (stderr or stdout or f"SSH exit code {rc}").strip()[:300]
        return (
            False,
            f"⚠️ **Seerr Metadata Self-Healer Error**: Host 1 SSH runner failed (rc={rc}): `{err_detail}`",
            {"ok": False, "dry_run": dry_run, "has_activity": True, "ssh_rc": rc, "error": err_detail},
        )

    payload = _parse_remote_output(stdout)
    if not isinstance(payload, dict):
        snippet = (stdout or stderr or "(empty output)").strip()[:300]
        return (
            False,
            f"⚠️ **Seerr Metadata Self-Healer Error**: Could not parse Host 1 JSON output: `{snippet}`",
            {"ok": False, "dry_run": dry_run, "has_activity": True, "error": "invalid_json"},
        )

    if payload.get("error"):
        err_msg = str(payload["error"])
        return (
            False,
            f"⚠️ **Seerr Metadata Self-Healer Error**: {err_msg}",
            {**payload, "ok": False, "has_activity": True},
        )

    # Deduplicate un-healable "No show returned from API for ID <tvdbId>" entries
    state = _load_state(resolved_state_file)
    reported_map: dict[str, Any] = dict(state.get("reported_unmapped_tvdb_ids") or {})
    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    missing_entries = payload.get("missing_show_tvdb_ids") or []
    new_unmapped: list[dict[str, Any]] = []
    known_unmapped: list[dict[str, Any]] = []

    for entry in missing_entries:
        tvdb_key = str(entry.get("tvdb_id"))
        if tvdb_key in reported_map:
            known_unmapped.append(entry)
            reported_map[tvdb_key]["last_seen"] = now_iso
        else:
            new_unmapped.append(entry)
            reported_map[tvdb_key] = {
                "first_seen": now_iso,
                "last_seen": now_iso,
                "sample": str(entry.get("sample", ""))[:200],
            }

    healed = payload.get("healed") or []
    would_delete = payload.get("would_delete") or []
    skipped_with_requests = payload.get("skipped_with_requests") or []
    delete_errors = payload.get("delete_errors") or []
    api_errors = payload.get("api_errors") or []
    plex_scan_triggered = bool(payload.get("plex_scan_triggered", False))
    plex_scan_error = payload.get("plex_scan_error")

    if not dry_run:
        state["reported_unmapped_tvdb_ids"] = reported_map
        state["last_run_utc"] = now_iso
        state["last_healed_count"] = len(healed)
        _save_state(resolved_state_file, state)

    ok, report, has_activity = _format_report(
        dry_run=dry_run,
        healed=healed,
        would_delete=would_delete,
        skipped_with_requests=skipped_with_requests,
        new_unmapped=new_unmapped,
        plex_scan_triggered=plex_scan_triggered,
        plex_scan_error=plex_scan_error,
        delete_errors=delete_errors,
        api_errors=api_errors,
    )

    meta: dict[str, Any] = {
        "ok": ok,
        "dry_run": dry_run,
        "has_activity": has_activity,
        "candidates_checked": int(payload.get("candidates_checked", 0)),
        "healed": healed,
        "healed_count": len(healed),
        "would_delete": would_delete,
        "skipped_with_requests": skipped_with_requests,
        "new_unmapped_tvdb_ids": [e["tvdb_id"] for e in new_unmapped],
        "known_unmapped_tvdb_ids": [e["tvdb_id"] for e in known_unmapped],
        "plex_scan_triggered": plex_scan_triggered,
        "plex_scan_error": plex_scan_error,
        "delete_errors": delete_errors,
        "api_errors": api_errors,
    }
    return ok, report, meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Daily Seerr metadata self-healer for stale zero-request TVDB/TMDB collisions."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect Seerr DB/logs/API and report stale rows without deleting or triggering a Plex scan.",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress output on nominal runs (only print when rows are healed, new issues appear, or errors occur).",
    )
    args = parser.parse_args(argv)

    ok, report, meta = run_seerr_metadata_healer(dry_run=args.dry_run)
    has_activity = bool(meta.get("has_activity"))
    if report and (not args.quiet or has_activity or not ok):
        print(report)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
