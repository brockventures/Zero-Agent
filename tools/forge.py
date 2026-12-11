#!/usr/bin/env python3
# ruff: noqa
"""
forge.py — FORGE Engine (Federated Orchestration, Runtime & Gated Execution)

Unifies four core runtime pillars in a single WAL-mode SQLite state machine (/workspace/data/forge.db):
1. Activity-Renewed Lease & Heartbeat Engine: Replaces blind wall-clock guillotines with 4-signal
   ground-truth progress leases (stdout deltas, child PIDs, SDK task logs, subagent transcripts)
   plus a 3-strike runaway tool-loop circuit breaker.
2. Multi-Chunk Spec-Driven Build Queue (#forge): Executes Tier 2/3 engineering plans in isolated
   git worktrees using gemini-4-neon-medium (with escalation to gemini-4-neon-high and gemini-4-carbon-high), enforcing
   pre-enqueue target-file overlap guards, Turn-0 AST/symbol snippet hydration (target_symbols +
   shared_context), per-chunk multi-repo routing, optional verification_cmd with auto-baseline
   lint/test fallback, live #forge widget updates, and originating-channel completion wakeups.
3. Native Detached Job Runner (`forge.py job`): Spawns and supervises long-running non-LLM shell
   jobs (>90s) directly in SQLite (`forge_jobs`) with flock idempotency and outbox delivery,
   retiring standalone `detached_runner.py` metadata files.
4. Deterministic Decisions Framework: Backs inline Discord Approve / Edit / Dismiss cards with
   SQLite action payloads executed in <1s at zero token cost.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import difflib
import fcntl
import fnmatch
import glob
import inspect
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import discord
import requests

WORKSPACE_DIR = Path("/workspace")
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(1, str(_REPO_ROOT / "tools"))
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.append(str(WORKSPACE_DIR))
TOOLS_DIR = WORKSPACE_DIR / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.append(str(TOOLS_DIR))


def _ensure_pytest_importlib_mode_on_collection() -> None:
    """Promote active pytest prepend collection to importlib mode so duplicate test_forge.py basenames co-collect cleanly."""
    if "_pytest.python" not in sys.modules:
        return
    frame = inspect.currentframe()
    try:
        cur = frame.f_back if frame is not None else None
        while cur is not None:
            cfg = cur.f_locals.get("config")
            opt = getattr(cfg, "option", None)
            if getattr(opt, "importmode", None) == "prepend":
                opt.importmode = "importlib"
                break
            cur = cur.f_back
    finally:
        del frame


_ensure_pytest_importlib_mode_on_collection()

try:
    from tools.bridge_models import (
        MODEL_TIER_FAST,
        MODEL_TIER_HIGH,
        MODEL_TIER_MEDIUM,
    )
except ImportError:
    from bridge_models import (
        MODEL_TIER_FAST,
        MODEL_TIER_HIGH,
        MODEL_TIER_MEDIUM,
    )

DATA_DIR = WORKSPACE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
FORGE_LOGS_DIR = DATA_DIR / "forge_logs"
FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
TASKS_DIR = DATA_DIR / "detached_tasks"
TASKS_DIR.mkdir(parents=True, exist_ok=True)


def get_forge_worktree_root() -> Path:
    """Resolve root directory for isolated FORGE chunk worktrees (NVMe /workspace/data/forge-worktrees by default, /tmp fallback)."""
    env_root = os.environ.get("FORGE_WORKTREE_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    if DATA_DIR.is_dir() and os.access(DATA_DIR, os.W_OK):
        return DATA_DIR / "forge-worktrees"
    return Path("/tmp")


def get_chunk_worktree_dir(chunk_id: str) -> Path:
    """Return the isolated git worktree directory path for a given chunk_id."""
    return get_forge_worktree_root() / f"forge-wt-{chunk_id}"

DEFAULT_BRAIN_DIR = Path("/root/.gemini/antigravity-cli/brain")
PT_TZ = ZoneInfo("America/Los_Angeles")

FORGE_CHANNEL_ID = 1562899941595160657
FORGE_HEADER_MESSAGE_ID = 1563755730161631280
FORGE_HEADER_ID_CACHE_FILE = DATA_DIR / ".forge_header_msg_id.txt"
ZERO_CHAT_CHANNEL_ID = 1542081375287640084


def get_forge_header_message_id(default_id: int = FORGE_HEADER_MESSAGE_ID) -> int:
    """Resolve active #forge pinned header message ID, reading FORGE_HEADER_ID_CACHE_FILE when using default_id."""
    if int(default_id) != FORGE_HEADER_MESSAGE_ID:
        return int(default_id)
    for cand in (
        FORGE_HEADER_ID_CACHE_FILE,
        DATA_DIR / ".forge_header_msg_id.txt",
        Path("/opt/zero/workspace/data/.forge_header_msg_id.txt"),
        Path("/baseball/data/.forge_header_msg_id.txt"),
    ):
        try:
            if cand.exists() and cand.is_file():
                raw = cand.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    return int(raw)
        except Exception:
            pass
    return int(default_id)
ZERO_OPS_CHANNEL_ID = 1544953279664889888
BASEBALL_CHANNEL_ID = 1548196929308065893
VAULT_CHANNEL_ID = 1550577910757458015
OWNER_USER_ID = int(os.getenv("DISCORD_OWNER_ID", "179407724335988736"))

DEFAULT_WORKER_MODEL = MODEL_TIER_MEDIUM
ESCALATION_WORKER_MODEL = MODEL_TIER_HIGH
FINAL_ESCALATION_WORKER_MODEL = "gemini-4-carbon-high"
PREFLIGHT_ARCHITECT_MODEL = MODEL_TIER_HIGH
CORE_INFRA_PREFLIGHT_PATHS = (
    "tools/bridge",
    "tools/forge.py",
    "tools/batch_guard.py",
    "tools/nas_config.py",
)
AUTO_DEPLOY_REPO_HOOKS: dict[str, dict[str, Any]] = {
    "mirrormere": {
        "name": "Auto-Deploy Hearth to Host 2",
        "command": "python3 /workspace/tools/deploy_hearth.py",
        "timeout": 600,
    },
}
DEFAULT_LEASE_TTL_SECONDS = 300.0

WORKER_MODEL_FALLBACK_MAP: dict[str, str] = {
    "gemini-3.8-flash-high": DEFAULT_WORKER_MODEL,
    "gemini-3.8-flash-medium": DEFAULT_WORKER_MODEL,
    "gemini-3.8-flash-low": DEFAULT_WORKER_MODEL,
    "gemini-3.8-flash": DEFAULT_WORKER_MODEL,
    "gemini-4-hydrogen-medium": DEFAULT_WORKER_MODEL,
    "gemini-4-hydrogen-high": DEFAULT_WORKER_MODEL,
    "gemini-4-hydrogen-xhigh": DEFAULT_WORKER_MODEL,
    "gemini-4-neon-low": DEFAULT_WORKER_MODEL,
    "gemini-4-neon-medium": ESCALATION_WORKER_MODEL,
    "gemini-4-neon-high": FINAL_ESCALATION_WORKER_MODEL,
    "gemini-4-neon-xhigh": FINAL_ESCALATION_WORKER_MODEL,
    "gemini-4-argon-low": DEFAULT_WORKER_MODEL,
    "gemini-4-argon-medium": DEFAULT_WORKER_MODEL,
    "gemini-4-argon-high": ESCALATION_WORKER_MODEL,
    "gemini-4-carbon-high": FINAL_ESCALATION_WORKER_MODEL,
}
if MODEL_TIER_FAST not in WORKER_MODEL_FALLBACK_MAP:
    WORKER_MODEL_FALLBACK_MAP[MODEL_TIER_FAST] = DEFAULT_WORKER_MODEL
if MODEL_TIER_MEDIUM not in WORKER_MODEL_FALLBACK_MAP:
    WORKER_MODEL_FALLBACK_MAP[MODEL_TIER_MEDIUM] = ESCALATION_WORKER_MODEL
if MODEL_TIER_HIGH not in WORKER_MODEL_FALLBACK_MAP:
    WORKER_MODEL_FALLBACK_MAP[MODEL_TIER_HIGH] = FINAL_ESCALATION_WORKER_MODEL


_LEGACY_FLASH_PREFIXES = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "3.8-flash",
    "3.7-flash",
    "3.6-flash",
    "3.5-flash",
    "flash-",
)


def normalize_worker_model(model: Optional[str]) -> str:
    """Normalize blank or legacy 3.x Flash worker_model values to DEFAULT_WORKER_MODEL."""
    raw = str(model or "").strip()
    if not raw:
        return DEFAULT_WORKER_MODEL
    lower = raw.lower()
    if lower in ("flash", "3.8") or lower.startswith(_LEGACY_FLASH_PREFIXES):
        return DEFAULT_WORKER_MODEL
    return raw


def resolve_worker_model_for_attempt(
    base_model: Optional[str] = None,
    attempt: int = 1,
    max_attempts: int = 3,
) -> str:
    """Resolve the tiered worker model ladder (Attempt 1: Neon Medium -> Attempt 2: Neon High -> Attempt 3: Carbon High)."""
    clean_base = normalize_worker_model(base_model)
    if attempt >= max_attempts:
        return FINAL_ESCALATION_WORKER_MODEL
    if attempt >= 2 and clean_base in (
        DEFAULT_WORKER_MODEL,
        MODEL_TIER_FAST,
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-xhigh",
        "gemini-4-neon-low",
        "gemini-4-argon-low",
        "gemini-4-argon-medium",
    ):
        return ESCALATION_WORKER_MODEL
    return clean_base


def is_unrecognized_model_error(output_text: str) -> bool:
    """Return True if agy output indicates the requested --model is not recognized as a known model."""
    if not output_text:
        return False
    lower = output_text.lower()
    return (
        "is not recognized as a known model" in lower
        or "invalid model selection" in lower
    )


def resolve_worker_model_fallback(
    failed_model: str,
    attempt: int = 1,
    max_attempts: int = 3,
    rejected_models: Optional[set[str]] = None,
) -> str:
    """Resolve fallback worker model when agy rejects a model as unrecognized without burning an attempt."""
    rej = set(rejected_models or set())
    if failed_model:
        rej.add(failed_model)
    if attempt >= max_attempts and FINAL_ESCALATION_WORKER_MODEL not in rej:
        return FINAL_ESCALATION_WORKER_MODEL
    if attempt == 2 and ESCALATION_WORKER_MODEL not in rej:
        return ESCALATION_WORKER_MODEL
    mapped = WORKER_MODEL_FALLBACK_MAP.get(failed_model, DEFAULT_WORKER_MODEL)
    if mapped not in rej:
        return mapped
    for candidate in (
        DEFAULT_WORKER_MODEL,
        ESCALATION_WORKER_MODEL,
        FINAL_ESCALATION_WORKER_MODEL,
        "gemini-4-carbon-high",
    ):
        if candidate not in rej:
            return candidate
    return ESCALATION_WORKER_MODEL


def _build_low_priority_prefix() -> list[str]:
    """Return nice/ionice prefix when available so background FORGE workers yield CPU/IO to interactive turns."""
    prefix: list[str] = []
    if shutil.which("nice"):
        prefix.extend(["nice", "-n", "15"])
    if shutil.which("ionice"):
        prefix.extend(["ionice", "-c", "2", "-n", "7"])
    return prefix


def _apply_low_priority() -> None:
    """Lower CPU/IO scheduling priority inside a forked child process (preexec_fn)."""
    try:
        os.nice(15)
    except Exception:
        pass
    try:
        if shutil.which("ionice"):
            subprocess.run(
                ["ionice", "-c", "2", "-n", "7", "-p", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
    except Exception:
        pass


def resolve_default_forge_db_path() -> Path:
    """Resolve the shared cross-container FORGE SQLite path on Host 2 when present, falling back cleanly if broken."""
    env_override = os.getenv("FORGE_DB_PATH", "").strip()
    if env_override:
        return Path(env_override)
    shared_baseball_data = Path("/baseball/data")
    if shared_baseball_data.exists() and shared_baseball_data.is_dir():
        cand = shared_baseball_data / "forge.db"
        if not (cand.is_symlink() and not cand.exists()):
            return cand
    return DATA_DIR / "forge.db"


FORGE_DB_PATH = resolve_default_forge_db_path()

PEER_FORGE_DB_CANDIDATES: list[Path] = [
    Path("/baseball/data/forge.db"),
    Path("/opt/zero/workspace/data/forge.db"),
    DATA_DIR / "forge.db",
]


def _get_peer_forge_db_paths(primary_db_path: Path | str = FORGE_DB_PATH) -> list[Path]:
    """Return readable peer FORGE SQLite paths across containers when querying production DB."""
    primary = Path(primary_db_path)
    try:
        if primary.resolve() != FORGE_DB_PATH.resolve():
            return []
    except Exception:
        return []

    peers: list[Path] = []
    seen: set[Path] = set()
    try:
        seen.add(primary.resolve())
    except Exception:
        seen.add(primary)

    for p in PEER_FORGE_DB_CANDIDATES:
        try:
            if p.exists() and p.is_file() and os.access(p, os.R_OK):
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    peers.append(p)
        except Exception:
            pass
    return peers


def _query_unified_rows(
    sql: str,
    params: tuple = (),
    db_path: Path | str = FORGE_DB_PATH,
    sort_key: Optional[str] = None,
    reverse: bool = True,
    limit: Optional[int] = None,
) -> list[dict]:
    """Execute query across primary DB and any readable peer DBs, deduplicating rows by `id`."""
    db_paths = [Path(db_path)] + _get_peer_forge_db_paths(db_path)
    by_id: dict[str, dict] = {}
    rows_without_id: list[dict] = []

    def _row_ts(r: dict) -> float:
        for k in ("updated_at", "end_time", "start_time", "created_at"):
            v = r.get(k)
            if v is not None:
                try:
                    return float(v)
                except (ValueError, TypeError):
                    pass
        return 0.0

    seen_paths: set[Path] = set()
    for p in db_paths:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if rp in seen_paths:
            continue
        seen_paths.add(rp)

        try:
            with get_db_connection(p) as conn:
                fetched = conn.execute(sql, params).fetchall()
                for item in fetched:
                    d = dict(item)
                    rid = d.get("id")
                    if rid is not None:
                        rid_str = str(rid)
                        if rid_str not in by_id or _row_ts(d) >= _row_ts(by_id[rid_str]):
                            by_id[rid_str] = d
                    else:
                        rows_without_id.append(d)
        except Exception:
            pass

    combined = list(by_id.values()) + rows_without_id

    if sort_key:
        def _get_sort_val(r: dict):
            val = r.get(sort_key)
            if val is None:
                return float("-inf") if reverse else float("inf")
            try:
                return float(val)
            except (ValueError, TypeError):
                return str(val)

        combined.sort(key=_get_sort_val, reverse=reverse)

    if limit is not None and limit > 0:
        combined = combined[:limit]

    return combined


def is_ivy_container() -> bool:
    """Return True if executing inside discord-ivy-agent (#baseball)."""
    return (
        os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(BASEBALL_CHANNEL_ID)
        or Path("/opt/zero/workspace").exists()
    )


def is_vulcan_container() -> bool:
    """Return True if executing inside discord-vulcan-agent (#forge)."""
    for env_var in ("FORGE_AGENT_ROLE", "AGENT_ROLE", "ZERO_AGENT_ROLE", "AGENT_NAME"):
        val = os.getenv(env_var, "").strip().lower()
        if val == "vulcan":
            return True
        if val in ("zero", "ivy"):
            return False
    for env_var in ("CONTAINER_NAME", "HOSTNAME"):
        val = os.getenv(env_var, "").strip().lower()
        if "vulcan" in val:
            return True
        if "ivy" in val or "antigravity" in val or "zero" in val:
            return False
    try:
        from tools.bridge_state import is_vulcan_agent
    except ImportError:
        try:
            from bridge_state import is_vulcan_agent
        except ImportError:
            is_vulcan_agent = None
    if is_vulcan_agent is not None and is_vulcan_agent():
        return True
    return os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(FORGE_CHANNEL_ID)


def _get_current_container_role() -> str:
    """Return the active container role ('zero', 'vulcan', or 'ivy') for PID namespace ownership."""
    if is_ivy_container():
        return "ivy"
    if is_vulcan_container():
        return "vulcan"
    for env_var in ("FORGE_AGENT_ROLE", "AGENT_ROLE", "ZERO_AGENT_ROLE", "AGENT_NAME"):
        val = os.getenv(env_var, "").strip().lower()
        if val == "ivy":
            return "ivy"
        if val in ("zero", "vulcan"):
            break
    return "zero"


def _get_current_agent_key() -> str:
    """Return the active agent identifier ('vulcan', 'ivy', or 'zero')."""
    agent_name = os.getenv("AGENT_NAME", "").strip().lower()
    try:
        from tools.bridge_state import is_vulcan_agent
    except ImportError:
        try:
            from bridge_state import is_vulcan_agent
        except ImportError:
            def is_vulcan_agent() -> bool:
                return (
                    os.getenv("AGENT_ROLE", "").strip().lower() == "vulcan"
                    or os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(FORGE_CHANNEL_ID)
                )
    if agent_name == "vulcan" or is_vulcan_agent():
        return "vulcan"
    if agent_name == "ivy" or is_ivy_container():
        return "ivy"
    return "zero"


_VALID_SPEC_AUTHORS = frozenset({"zero", "ivy", "vulcan"})


def _normalize_spec_author(value: Any) -> Optional[str]:
    """Normalize a build spec author identifier to 'zero', 'ivy', or 'vulcan' if valid."""
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    return norm if norm in _VALID_SPEC_AUTHORS else None


def _resolve_build_spec_author(plan_or_build: Any) -> str:
    """Resolve the build spec author ('zero', 'ivy', or 'vulcan') from a plan dict or forge_builds row.

    Respects explicit `created_by` / `spec_author` on the record or inside `plan_json`,
    and falls back strictly via `origin_channel_id` (`BASEBALL_CHANNEL_ID` -> 'ivy',
    `FORGE_CHANNEL_ID` -> 'vulcan', else 'zero') without consulting `_get_current_agent_key()`.
    """
    if isinstance(plan_or_build, dict):
        record: dict[str, Any] = plan_or_build
    elif isinstance(plan_or_build, sqlite3.Row) or hasattr(plan_or_build, "keys"):
        try:
            record = dict(plan_or_build)
        except Exception:
            record = {}
    else:
        record = {}

    for key in ("created_by", "spec_author"):
        author = _normalize_spec_author(record.get(key))
        if author:
            return author

    parsed_plan: dict[str, Any] = {}
    raw_plan_json = record.get("plan_json")
    if isinstance(raw_plan_json, dict):
        parsed_plan = raw_plan_json
    elif isinstance(raw_plan_json, str) and raw_plan_json.strip():
        try:
            loaded = json.loads(raw_plan_json)
            if isinstance(loaded, dict):
                parsed_plan = loaded
        except Exception:
            parsed_plan = {}

    for key in ("created_by", "spec_author"):
        author = _normalize_spec_author(parsed_plan.get(key))
        if author:
            return author

    raw_cid = record.get("origin_channel_id")
    if raw_cid in (None, "", 0):
        raw_cid = parsed_plan.get("origin_channel_id")
    if raw_cid in (None, "", 0):
        raw_cid = record.get("channel_id") or parsed_plan.get("channel_id")

    try:
        cid = int(str(raw_cid).strip()) if raw_cid is not None and str(raw_cid).strip() else None
    except (TypeError, ValueError):
        cid = None

    if cid == BASEBALL_CHANNEL_ID:
        return "ivy"
    if cid == FORGE_CHANNEL_ID:
        return "vulcan"
    return "zero"


def _resolve_enqueue_spec_author(plan: dict) -> str:
    """Resolve `created_by` at enqueue/stage time: explicit field, else active agent, else origin channel."""
    for key in ("created_by", "spec_author"):
        author = _normalize_spec_author(plan.get(key))
        if author:
            return author
    cur_agent = _normalize_spec_author(_get_current_agent_key())
    if cur_agent:
        return cur_agent
    return _resolve_build_spec_author(plan)


def _resolve_job_author(meta: Any) -> str:
    """Resolve the launching agent ('zero', 'ivy', or 'vulcan') from detached job metadata.

    Respects explicit `created_by` / `spec_author` on `meta`, and falls back
    deterministically via `channel` / `channel_id` (`baseball` / `BASEBALL_CHANNEL_ID` -> 'ivy',
    `forge` / `FORGE_CHANNEL_ID` -> 'vulcan', else 'zero') without consulting `_get_current_agent_key()`.
    """
    if isinstance(meta, dict):
        record: dict[str, Any] = meta
    elif isinstance(meta, sqlite3.Row) or hasattr(meta, "keys"):
        try:
            record = dict(meta)
        except Exception:
            record = {}
    else:
        record = {}

    for key in ("created_by", "spec_author", "agent", "author"):
        author = _normalize_spec_author(record.get(key))
        if author:
            return author

    raw_ch = record.get("channel")
    if raw_ch in (None, ""):
        raw_ch = record.get("channel_id")
    if raw_ch in (None, ""):
        raw_ch = record.get("origin_channel_id")
    norm_ch = str(raw_ch or "").strip().lstrip("<").rstrip(">").lstrip("#").strip().lower()
    if norm_ch in ("baseball", str(BASEBALL_CHANNEL_ID)):
        return "ivy"
    if norm_ch in ("forge", str(FORGE_CHANNEL_ID)):
        return "vulcan"
    return "zero"


def _get_ancestor_pids() -> set[int]:
    """Return the set of ancestor PIDs up to PID 1 for the current process."""
    pids = set()
    cur = os.getpid()
    for _ in range(12):
        if cur <= 1 or cur in pids:
            break
        pids.add(cur)
        try:
            stat_txt = Path(f"/proc/{cur}/stat").read_text(encoding="utf-8")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 2 :].split()
                if len(fields) >= 2 and fields[1].isdigit():
                    cur = int(fields[1])
                    continue
        except Exception:
            pass
        break
    return pids


def _is_channel_turn_actively_in_flight(channel_id_or_name: str, max_age_s: float = 600.0) -> bool:
    """Return True if the specified channel currently has an active in-flight agent turn."""
    in_flight_file = DATA_DIR / "in_flight_turn.json"
    if not in_flight_file.exists():
        return False
    try:
        raw_ch = str(channel_id_or_name).strip().lstrip("#")
        if raw_ch.isdigit():
            target_cid = raw_ch
        elif raw_ch == "baseball":
            target_cid = str(BASEBALL_CHANNEL_ID)
        elif raw_ch == "zero-chat":
            target_cid = str(ZERO_CHAT_CHANNEL_ID)
        elif raw_ch == "zero-ops":
            target_cid = str(ZERO_OPS_CHANNEL_ID)
        else:
            target_cid = raw_ch
            try:
                from tools.outbox import resolve_channel
                _, res_id = resolve_channel(raw_ch)
                if res_id:
                    target_cid = str(res_id)
            except Exception:
                pass
        data = json.loads(in_flight_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        now = time.time()
        entry = data.get(target_cid)
        if not isinstance(entry, dict) and str(data.get("channel_id", "")) == target_cid:
            entry = data
        if isinstance(entry, dict):
            ts = float(entry.get("ts") or 0.0)
            if (now - ts) < max_age_s:
                pid = entry.get("pid")
                if isinstance(pid, int) and pid > 1:
                    return Path(f"/proc/{pid}").exists()
                return True
    except Exception:
        pass
    return False


def get_default_origin_channel() -> str:
    """Return the default origin channel name/ID for the active container or in-flight turn."""
    env_cid = os.getenv("DISCORD_CHANNEL_ID", "").strip()
    if env_cid == str(BASEBALL_CHANNEL_ID):
        return "baseball"
    if env_cid:
        return env_cid

    # Fallback: inspect /workspace/data/in_flight_turn.json to match ancestor agy worker PID
    # or single active in-flight turn when DISCORD_CHANNEL_ID is not set in the environment.
    in_flight_file = DATA_DIR / "in_flight_turn.json"
    if in_flight_file.exists():
        try:
            data = json.loads(in_flight_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ancestors = _get_ancestor_pids()
                now = time.time()
                active_candidates: list[tuple[float, str]] = []
                for k, v in data.items():
                    if not str(k).isdigit() or not isinstance(v, dict):
                        continue
                    ts = float(v.get("ts") or 0.0)
                    if (now - ts) > 900.0:
                        continue
                    v_pid = v.get("pid")
                    if isinstance(v_pid, int) and v_pid in ancestors:
                        return "baseball" if str(k) == str(BASEBALL_CHANNEL_ID) else str(k)
                    active_candidates.append((ts, str(k)))
                if len(active_candidates) == 1:
                    only_cid = active_candidates[0][1]
                    return "baseball" if only_cid == str(BASEBALL_CHANNEL_ID) else only_cid
        except Exception:
            pass
    return "zero-chat"


def _parse_env_file_token(env_path: Path, key: str = "DISCORD_BOT_TOKEN") -> Optional[str]:
    """Read a token value for `key=` from a dotenv file if it exists and is non-empty."""
    if not env_path.exists():
        return None
    try:
        prefix = f"{key}="
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith(prefix):
                val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    except Exception:
        pass
    return None


def _get_discord_token(
    for_forge_channel: bool = False,
    for_channel_id: Optional[int] = None,
) -> Optional[str]:
    """Retrieve Discord bot token across Zero (/secrets), Vulcan, and Ivy (.env) environments.

    When `for_forge_channel=True` or `for_channel_id == FORGE_CHANNEL_ID`, prefers
    `VULCAN_DISCORD_TOKEN` / `VULCAN_BOT_TOKEN` / `FORGE_BOT_TOKEN` if configured
    (especially when `AGENT_ROLE=vulcan` or `VULCAN_DELEGATED=1`).
    When `for_channel_id == BASEBALL_CHANNEL_ID` (or running inside Ivy without a specific
    non-baseball target), resolves strictly to Ivy's bot token and never falls back to
    Zero's primary `DISCORD_BOT_TOKEN`.
    When `AGENT_ROLE=vulcan` targets a non-`#forge`, non-`#baseball` channel, resolves
    strictly from Zero token sources and never falls back to Vulcan's own bot token.
    """
    is_forge_target = bool(for_forge_channel or (for_channel_id is not None and int(for_channel_id) == FORGE_CHANNEL_ID))
    in_ivy = is_ivy_container()
    is_baseball_target = bool(
        (for_channel_id is not None and int(for_channel_id) == BASEBALL_CHANNEL_ID)
        or (not is_forge_target and for_channel_id is None and in_ivy)
    )
    is_vulcan_role = os.getenv("AGENT_ROLE", "").strip().lower() == "vulcan"
    vulcan_active = (
        is_vulcan_role
        or os.getenv("VULCAN_DELEGATED", "").strip().lower() in {"1", "true", "yes"}
    )
    if is_forge_target:
        token_keys = (
            ("VULCAN_DISCORD_TOKEN", "VULCAN_BOT_TOKEN", "FORGE_BOT_TOKEN")
            if vulcan_active
            else ("VULCAN_DISCORD_TOKEN", "VULCAN_BOT_TOKEN", "FORGE_BOT_TOKEN")
        )
        for env_key in token_keys:
            val = os.getenv(env_key, "").strip()
            if val:
                return val
        for sec_p in (Path("/secrets/env.json"), Path("/opt/zero/secrets/env.json")):
            if sec_p.exists():
                try:
                    sec_data = json.loads(sec_p.read_text(encoding="utf-8"))
                    for env_key in token_keys:
                        val = str(sec_data.get(env_key) or "").strip()
                        if val:
                            return val
                except Exception:
                    pass
    if is_forge_target and in_ivy:
        val = _parse_env_file_token(Path("/opt/zero/.env"), "DISCORD_BOT_TOKEN")
        if val:
            return val
    if is_baseball_target and not is_forge_target:
        if in_ivy:
            val = os.getenv("DISCORD_BOT_TOKEN", "").strip()
            if val:
                return val
            for env_cand in (Path("/app/.env"), Path("/workspace/.env"), Path(".env")):
                val = _parse_env_file_token(env_cand, "DISCORD_BOT_TOKEN")
                if val:
                    return val
        ivy_keys = ("IVY_DISCORD_TOKEN", "IVY_BOT_TOKEN")
        for env_key in ivy_keys:
            val = os.getenv(env_key, "").strip()
            if val:
                return val
        for sec_p in (
            Path("/secrets/env.json"),
            Path("/opt/zero/secrets/env.json"),
            Path("/docker/discord-agy-agent/secrets/env.json"),
        ):
            if sec_p.exists():
                try:
                    sec_data = json.loads(sec_p.read_text(encoding="utf-8"))
                    for env_key in ivy_keys:
                        val = str(sec_data.get(env_key) or "").strip()
                        if val:
                            return val
                except Exception:
                    pass
        val = _parse_env_file_token(Path("/docker/discord-ivy-agent/.env"), "DISCORD_BOT_TOKEN")
        if val:
            return val
        return None
    # For cross-channel cards/notifications outside #forge and #baseball, check Zero's token sources first.
    if not is_forge_target:
        zero_keys = ("ZERO_DISCORD_TOKEN", "ZERO_BOT_TOKEN")
        for env_key in zero_keys:
            val = os.getenv(env_key, "").strip()
            if val:
                return val
        sec_datas: list[dict] = []
        for sec_p in (
            Path("/secrets/env.json"),
            Path("/opt/zero/secrets/env.json"),
            Path("/docker/discord-agy-agent/secrets/env.json"),
        ):
            if sec_p.exists():
                try:
                    sec_data = json.loads(sec_p.read_text(encoding="utf-8"))
                    if isinstance(sec_data, dict):
                        sec_datas.append(sec_data)
                except Exception:
                    pass
        for sec_data in sec_datas:
            for env_key in zero_keys:
                val = str(sec_data.get(env_key) or "").strip()
                if val:
                    return val
        for sec_data in sec_datas:
            val = str(sec_data.get("DISCORD_BOT_TOKEN") or "").strip()
            if val:
                return val
        for tok_p in (
            Path("/secrets/discord_token"),
            Path("/opt/zero/secrets/discord_token"),
        ):
            if tok_p.exists():
                try:
                    val = tok_p.read_text(encoding="utf-8").strip()
                    if val:
                        return val
                except Exception:
                    pass
        for zero_env in (
            Path("/opt/zero/.env"),
            Path("/docker/discord-agy-agent/.env"),
        ):
            val = _parse_env_file_token(zero_env, "DISCORD_BOT_TOKEN")
            if val:
                return val
        if is_vulcan_role:
            return None
    try:
        from tools.deliver_image import get_discord_token
        return get_discord_token()
    except Exception:
        pass
    for env_cand in (Path("/app/.env"), Path("/workspace/.env"), Path(".env")):
        val = _parse_env_file_token(env_cand, "DISCORD_BOT_TOKEN")
        if val:
            return val
    for env_key in ("DISCORD_BOT_TOKEN", "VULCAN_DISCORD_TOKEN", "VULCAN_BOT_TOKEN", "FORGE_BOT_TOKEN"):
        val = os.getenv(env_key, "").strip()
        if val:
            return val
    return None


VULCAN_WEBHOOK_CACHE_PATHS: tuple[Path, ...] = (
    Path("/baseball/data/.vulcan_webhook.json"),
    DATA_DIR / ".vulcan_webhook.json",
    Path("/opt/zero/workspace/data/.vulcan_webhook.json"),
)

VULCAN_PROFILE_PATHS: tuple[Path, ...] = (
    WORKSPACE_DIR / ".agents" / "profiles" / "vulcan" / "GEMINI.md",
    Path("/opt/zero/workspace/.agents/profiles/vulcan/GEMINI.md"),
)

VULCAN_CORE_RULES: tuple[str, ...] = (
    "tool_roundtrip_minimization.md",
    "no_server_wide_search.md",
    "no_hardcoded_topology.md",
    "silent_background_execution.md",
    "autonomous_github_management.md",
)

VULCAN_BASEBALL_RULES: tuple[str, ...] = (
    "big_projection_engine_invariants.md",
    "sabermetric_modeling_invariants.md",
    "big_board_pro_invariants.md",
    "player_id_identity_invariants.md",
    "git_and_infrastructure_hygiene.md",
)

DEFAULT_VULCAN_GEMINI_MD = """# Vulcan (Verified Unattended Labor & Code Anvil Node) — FORGE Builder Profile

You are **Vulcan**, the autonomous headless build engineer for the FORGE pipeline.
Operate strictly inside your isolated git worktree, modify only Allowed Target Files,
run the Mandatory Verification Gate before finishing, and leave verified changes uncommitted for the FORGE supervisor.
"""


def _is_temp_path(path: Path | str) -> bool:
    """Return True if path resolves under standard temporary directories (/tmp or tempfile.gettempdir()). Fail-closed on error."""
    if not path:
        return False
    try:
        resolved = Path(path).resolve()
        temp_roots = {Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()}
        for root in temp_roots:
            try:
                if resolved == root or resolved.is_relative_to(root):
                    return True
            except AttributeError:
                root_str = str(root).rstrip("/")
                res_str = str(resolved)
                if res_str == root_str or res_str.startswith(root_str + "/"):
                    return True
        return False
    except Exception:
        return False


def _is_live_discord_blocked(req_fn: Any) -> bool:
    """Return True when running under pytest and req_fn is an unmocked requests.* function."""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if os.environ.get("FORGE_ALLOW_LIVE_DISCORD_IN_TESTS") == "1":
        return False
    mod_name = getattr(req_fn, "__module__", "") or ""
    return mod_name.startswith("requests")


def _get_vulcan_webhook(
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> Optional[dict]:
    """Return Vulcan's #forge Discord Webhook credentials (`{'id': ..., 'token': ...}`) in production."""
    if int(forge_channel_id) != FORGE_CHANNEL_ID or not _is_prod_forge_env(db_path):
        return None
    for cand in VULCAN_WEBHOOK_CACHE_PATHS:
        try:
            if cand.exists() and cand.is_file():
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") and data.get("token"):
                    return {"id": str(data["id"]), "token": str(data["token"]), "name": str(data.get("name") or "Vulcan")}
        except Exception:
            pass

    if _is_live_discord_blocked(requests.get):
        return None

    # If cache is missing, attempt to discover the webhook via Discord REST API using available tokens
    candidate_tokens: list[str] = []
    for tok in (
        _get_discord_token(for_forge_channel=True),
        _get_discord_token(for_forge_channel=False),
        os.getenv("DISCORD_BOT_TOKEN", "").strip(),
    ):
        if tok and tok not in candidate_tokens:
            candidate_tokens.append(tok)
    for sec_p in (Path("/secrets/env.json"), Path("/opt/zero/secrets/env.json")):
        if sec_p.exists():
            try:
                sec_data = json.loads(sec_p.read_text(encoding="utf-8"))
                val = str(sec_data.get("DISCORD_BOT_TOKEN") or "").strip()
                if val and val not in candidate_tokens:
                    candidate_tokens.append(val)
            except Exception:
                pass
    for env_cand in (Path("/app/.env"), Path("/opt/zero/.env"), Path("/workspace/.env")):
        if env_cand.exists():
            try:
                for line in env_cand.read_text(encoding="utf-8").splitlines():
                    if line.strip().startswith("DISCORD_BOT_TOKEN="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val and val not in candidate_tokens:
                            candidate_tokens.append(val)
            except Exception:
                pass

    for tok in candidate_tokens:
        try:
            resp = requests.get(
                f"https://discord.com/api/v10/channels/{forge_channel_id}/webhooks",
                headers={"Authorization": f"Bot {tok}"},
                timeout=10,
            )
            if resp.status_code == 200 and isinstance(resp.json(), list):
                for wh_item in resp.json():
                    if isinstance(wh_item, dict) and wh_item.get("id") and wh_item.get("token"):
                        wh_name = str(wh_item.get("name") or "")
                        if "vulcan" in wh_name.lower() or str(wh_item["id"]) == "1563745143365042236" or len(resp.json()) == 1:
                            wh_obj = {
                                "id": str(wh_item["id"]),
                                "token": str(wh_item["token"]),
                                "name": wh_name or "Vulcan",
                            }
                            try:
                                (DATA_DIR / ".vulcan_webhook.json").write_text(
                                    json.dumps(wh_obj), encoding="utf-8"
                                )
                            except Exception:
                                pass
                            return wh_obj
        except Exception:
            pass
    return None


DISCORD_IS_COMPONENTS_V2_FLAG = 1 << 15  # 32768
FORGE_V2_COLOR_RUNNING = 0x7AA2F7
FORGE_V2_COLOR_COMPLETED = 0x73DACA
FORGE_V2_COLOR_WARNING = 0xE0AF68
FORGE_V2_COLOR_FAILED = 0xF7768E
FORGE_V2_COLOR_CANCELLED = 0x9AA5CE
FORGE_V2_MAX_COMPONENTS = 40
FORGE_V2_MAX_CONTENT_CHARS = 3800
FORGE_V2_MAX_VISIBLE_CHUNKS = 8

_VULCAN_AVATAR_URL_CACHE: dict[tuple[str, str, int], Optional[str]] = {}
_AGENT_AVATAR_URL_CACHE: dict[tuple[str, int, str], Optional[str]] = {}


def _get_agent_discord_user_id(agent_key: str) -> Optional[int]:
    """Return the Discord bot user ID for 'zero' or 'ivy' via bridge_state with safe constant fallbacks."""
    norm_key = str(agent_key or "").strip().lower()
    if norm_key not in ("zero", "ivy"):
        return None
    try:
        from tools.bridge_state import IVY_USER_ID as _IVY_UID, ZERO_USER_ID as _ZERO_UID
    except ImportError:
        try:
            from bridge_state import IVY_USER_ID as _IVY_UID, ZERO_USER_ID as _ZERO_UID
        except ImportError:
            _ZERO_UID = int(os.getenv("DISCORD_ZERO_USER_ID", os.getenv("ZERO_USER_ID", "1542285964213358633")))
            _IVY_UID = int(os.getenv("DISCORD_IVY_USER_ID", "1541205716948353074"))
    return int(_ZERO_UID) if norm_key == "zero" else int(_IVY_UID)


def _resolve_vulcan_avatar_url(
    token: Optional[str],
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> Optional[str]:
    """Resolve and cache Vulcan's webhook or bot CDN avatar URL for Components V2 card thumbnails."""
    wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
    if not token and not wh:
        return None
    if _is_live_discord_blocked(requests.get):
        return None

    wh_id = str(wh.get("id") or "") if isinstance(wh, dict) else ""
    tok_key = (token or "")[:16]
    cache_key = (wh_id, tok_key, int(forge_channel_id))
    if cache_key in _VULCAN_AVATAR_URL_CACHE:
        return _VULCAN_AVATAR_URL_CACHE[cache_key]

    saw_ok_without_avatar = False
    if isinstance(wh, dict) and wh.get("id") and wh.get("token"):
        try:
            resp = requests.get(
                f"https://discord.com/api/v10/webhooks/{wh['id']}/{wh['token']}",
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                av = data.get("avatar") if isinstance(data, dict) else None
                wid = (data.get("id") if isinstance(data, dict) else None) or wh["id"]
                if wid and av:
                    ext = "gif" if str(av).startswith("a_") else "png"
                    url = f"https://cdn.discordapp.com/avatars/{wid}/{av}.{ext}?size=128"
                    _VULCAN_AVATAR_URL_CACHE[cache_key] = url
                    return url
                saw_ok_without_avatar = True
        except Exception:
            pass

    if token:
        try:
            resp = requests.get(
                "https://discord.com/api/v10/users/@me",
                headers={"Authorization": f"Bot {token}"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                uid = data.get("id") if isinstance(data, dict) else None
                av = data.get("avatar") if isinstance(data, dict) else None
                if uid and av:
                    ext = "gif" if str(av).startswith("a_") else "png"
                    url = f"https://cdn.discordapp.com/avatars/{uid}/{av}.{ext}?size=128"
                    _VULCAN_AVATAR_URL_CACHE[cache_key] = url
                    return url
                saw_ok_without_avatar = True
        except Exception:
            pass

    if saw_ok_without_avatar:
        _VULCAN_AVATAR_URL_CACHE[cache_key] = None
    return None


def _resolve_agent_avatar_url(
    agent_key: Optional[str],
    token: Optional[str],
    *,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> Optional[str]:
    """Resolve and cache a Discord CDN avatar URL for `agent_key` ('zero', 'ivy', or 'vulcan'), falling back to Vulcan."""
    norm_key = _normalize_spec_author(agent_key) or "vulcan"
    if norm_key == "vulcan":
        return _resolve_vulcan_avatar_url(token, db_path=db_path, forge_channel_id=forge_channel_id)

    user_id = _get_agent_discord_user_id(norm_key)
    if not user_id or not token:
        return _resolve_vulcan_avatar_url(token, db_path=db_path, forge_channel_id=forge_channel_id)

    if _is_live_discord_blocked(requests.get):
        return _resolve_vulcan_avatar_url(token, db_path=db_path, forge_channel_id=forge_channel_id)

    tok_key = (token or "")[:16]
    cache_key = (norm_key, int(user_id), tok_key)
    if cache_key in _AGENT_AVATAR_URL_CACHE:
        cached_url = _AGENT_AVATAR_URL_CACHE[cache_key]
        if cached_url is not None:
            return cached_url
        return _resolve_vulcan_avatar_url(token, db_path=db_path, forge_channel_id=forge_channel_id)

    try:
        resp = requests.get(
            f"https://discord.com/api/v10/users/{int(user_id)}",
            headers={"Authorization": f"Bot {token}"},
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            uid = (data.get("id") if isinstance(data, dict) else None) or str(user_id)
            av = data.get("avatar") if isinstance(data, dict) else None
            if uid and av:
                ext = "gif" if str(av).startswith("a_") else "png"
                url = f"https://cdn.discordapp.com/avatars/{uid}/{av}.{ext}?size=128"
                _AGENT_AVATAR_URL_CACHE[cache_key] = url
                return url
            _AGENT_AVATAR_URL_CACHE[cache_key] = None
    except Exception:
        pass

    return _resolve_vulcan_avatar_url(token, db_path=db_path, forge_channel_id=forge_channel_id)


_PUSH_PREVIEW_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_PUSH_PREVIEW_PREFIX_RE = re.compile(r"^\s*(?:-#|#+)\s*")
_PUSH_PREVIEW_MD_TOKEN_RE = re.compile(r"\*\*|\*|__|~~|`|(?<!<)#")


def _build_forge_push_preview_maps(
    *,
    forge_channel_id: int | None = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Assemble known channel and bot user name maps for FORGE push-preview snowflake resolution."""
    ch_map: dict[int, str] = {
        FORGE_CHANNEL_ID: "forge",
        ZERO_CHAT_CHANNEL_ID: "zero-chat",
        ZERO_OPS_CHANNEL_ID: "zero-ops",
        BASEBALL_CHANNEL_ID: "baseball",
    }
    if forge_channel_id is not None and int(forge_channel_id) == FORGE_CHANNEL_ID:
        ch_map[int(forge_channel_id)] = "forge"
    try:
        from tools.outbox import KNOWN_CHANNELS
    except Exception:
        try:
            from outbox import KNOWN_CHANNELS
        except Exception:
            KNOWN_CHANNELS = {}
    for ch_name, ch_id in KNOWN_CHANNELS.items():
        try:
            ch_map.setdefault(int(ch_id), str(ch_name))
        except Exception:
            continue
    if channel_names:
        ch_map.update(channel_names)

    usr_map: dict[int, str] = {}
    for agent_key, label in (("zero", "Zero"), ("ivy", "Ivy")):
        try:
            uid = _get_agent_discord_user_id(agent_key)
            if uid:
                usr_map[int(uid)] = label
        except Exception:
            pass
    try:
        from tools.bridge_state import VULCAN_USER_ID

        usr_map.setdefault(int(VULCAN_USER_ID), "Vulcan")
    except Exception:
        pass
    if user_names:
        usr_map.update(user_names)

    return ch_map, usr_map


def _resolve_forge_push_preview_snowflakes(
    text: str,
    *,
    forge_channel_id: int | None = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Resolve `<#id>`, `<@id>`, and `<@&id>` snowflakes inside FORGE plain-text push previews."""
    if not text or "<" not in text:
        return text
    ch_map, usr_map = _build_forge_push_preview_maps(
        forge_channel_id=forge_channel_id,
        channel_names=channel_names,
        user_names=user_names,
    )
    try:
        from tools.bridge_formatting import resolve_snowflakes_for_push_preview
    except ImportError:
        from bridge_formatting import resolve_snowflakes_for_push_preview
    return resolve_snowflakes_for_push_preview(
        text,
        guild=guild,
        bot=bot,
        channel_names=ch_map,
        user_names=usr_map,
        role_names=role_names,
    )


def _strip_push_preview_markdown(
    text: str,
    *,
    forge_channel_id: int | None = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Strip common Discord markdown formatting and resolve snowflakes for readable push previews."""
    cleaned = _PUSH_PREVIEW_MD_LINK_RE.sub(r"\1", str(text or ""))
    cleaned = _PUSH_PREVIEW_PREFIX_RE.sub("", cleaned)
    cleaned = _PUSH_PREVIEW_MD_TOKEN_RE.sub("", cleaned)
    if "<" in cleaned:
        cleaned = _resolve_forge_push_preview_snowflakes(
            cleaned,
            forge_channel_id=forge_channel_id,
            guild=guild,
            bot=bot,
            channel_names=channel_names,
            user_names=user_names,
            role_names=role_names,
        )
    return " ".join(cleaned.split())


def _truncate_push_preview(text: str, max_chars: int = 120) -> str:
    """Normalize whitespace and cap preview text at `max_chars` with `...`."""
    cleaned = " ".join(str(text or "").split())
    if max_chars <= 0:
        return ""
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    cut = cleaned[: max_chars - 3].rstrip()
    if not cut:
        return cleaned[:max_chars]
    return f"{cut}..."


def _iter_v2_text_displays(components: Any) -> list[str]:
    """Collect TextDisplay (type 10) content strings in document order from Components V2 trees."""
    if not isinstance(components, list):
        return []
    texts: list[str] = []
    for item in components:
        if not isinstance(item, dict):
            continue
        comp_type = item.get("type")
        if comp_type == 10:
            content = item.get("content")
            if isinstance(content, str):
                texts.append(content)
        elif comp_type in (17, 9) or isinstance(item.get("components"), list):
            texts.extend(_iter_v2_text_displays(item.get("components")))
    return texts


def _extract_v2_push_preview(
    payload: dict,
    max_chars: int = 120,
    *,
    forge_channel_id: int | None = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Extract a concise plain-text notification preview from a Components V2 payload."""
    if not isinstance(payload, dict):
        return ""
    for text in _iter_v2_text_displays(payload.get("components")):
        for raw_line in text.splitlines():
            if not raw_line.strip():
                continue
            cleaned = _strip_push_preview_markdown(
                raw_line,
                forge_channel_id=forge_channel_id,
                guild=guild,
                bot=bot,
                channel_names=channel_names,
                user_names=user_names,
                role_names=role_names,
            )
            if cleaned:
                return _truncate_push_preview(cleaned, max_chars=max_chars)
    return ""


def _build_forge_card_push_preview(
    prefix: str,
    title: str,
    max_chars: int = 120,
    *,
    forge_channel_id: int | None = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Build a single-line plain-text push preview like `FORGE Build: <title>`."""
    strip_kw: dict[str, Any] = {
        "forge_channel_id": forge_channel_id,
        "guild": guild,
        "bot": bot,
        "channel_names": channel_names,
        "user_names": user_names,
        "role_names": role_names,
    }
    clean_prefix = _strip_push_preview_markdown(prefix, **strip_kw)
    clean_title = _strip_push_preview_markdown(title, **strip_kw)
    if clean_prefix and clean_title:
        combined = f"{clean_prefix}: {clean_title}"
    else:
        combined = clean_prefix or clean_title
    return _truncate_push_preview(combined, max_chars=max_chars)


def _build_decision_card_push_preview(
    title: str,
    summary: str = "",
    max_chars: int = 140,
    *,
    forge_channel_id: int | None = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Build a concise single-line plain-text push preview from a Decision Card title and summary."""
    strip_kw: dict[str, Any] = {
        "forge_channel_id": forge_channel_id,
        "guild": guild,
        "bot": bot,
        "channel_names": channel_names,
        "user_names": user_names,
        "role_names": role_names,
    }
    clean_title = _strip_push_preview_markdown(title, **strip_kw)
    clean_summary_line = ""
    for raw_line in str(summary or "").splitlines():
        if not raw_line.strip():
            continue
        stripped = _strip_push_preview_markdown(raw_line, **strip_kw)
        if not stripped:
            continue
        if clean_title and stripped.casefold() == clean_title.casefold():
            continue
        clean_summary_line = stripped
        break

    if clean_title and clean_summary_line and len(clean_title) + 6 < max_chars:
        combined = f"{clean_title} — {clean_summary_line}"
    else:
        combined = clean_title or clean_summary_line
    return _truncate_push_preview(combined, max_chars=max_chars)


def _sanitize_forge_payload(payload: dict) -> tuple[dict, bool]:
    """Return `(send_payload, is_v2)` stripping empty `content`/`embeds` keys on Components V2 payloads."""
    is_v2 = bool(int(payload.get("flags") or 0) & DISCORD_IS_COMPONENTS_V2_FLAG)
    send_payload = dict(payload)
    if is_v2:
        if not send_payload.get("content"):
            send_payload.pop("content", None)
        if not send_payload.get("embeds"):
            send_payload.pop("embeds", None)
    return send_payload, is_v2


def _post_forge_channel_message(
    payload: dict,
    forge_channel_id: int,
    token: Optional[str],
    db_path: Path | str = FORGE_DB_PATH,
    preview_text: Optional[str] = None,
    *,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> Optional[int]:
    """Post a message/embed/V2 card to #forge using Vulcan's webhook profile (with bot token fallback).

    For Components V2 payloads, sends a plain-text push preview first and immediately upgrades
    that message in-place via PATCH so mobile clients render a readable notification body.
    """
    send_payload, is_v2 = _sanitize_forge_payload(payload)
    preview = ""
    if is_v2:
        raw_preview = (preview_text or "").strip() or _extract_v2_push_preview(
            send_payload,
            forge_channel_id=forge_channel_id,
            channel_names=channel_names,
            user_names=user_names,
            role_names=role_names,
        )
        preview = _resolve_forge_push_preview_snowflakes(
            raw_preview,
            forge_channel_id=forge_channel_id,
            channel_names=channel_names,
            user_names=user_names,
            role_names=role_names,
        )

    def _send_via_transport(
        *,
        post_url: str,
        direct_v2_url: str,
        patch_url_fmt: str,
        delete_url_fmt: str,
        headers: Optional[dict[str, str]] = None,
        post_prefix: Optional[dict[str, Any]] = None,
    ) -> Optional[int]:
        req_kw: dict[str, Any] = {"headers": headers} if headers else {}
        prefix = post_prefix or {}

        if is_v2 and preview and not _is_live_discord_blocked(requests.patch):
            preview_msg_id: Optional[int] = None
            try:
                step1_payload = {
                    **prefix,
                    "content": preview,
                    "allowed_mentions": {"parse": []},
                }
                resp1 = requests.post(post_url, json=step1_payload, timeout=10, **req_kw)
                if resp1.status_code < 300:
                    data1 = resp1.json()
                    raw_id = data1.get("id") if isinstance(data1, dict) else None
                    if raw_id is not None:
                        preview_msg_id = int(raw_id)
            except Exception:
                preview_msg_id = None

            if preview_msg_id is not None:
                upgrade_ok = False
                try:
                    patch_payload = {
                        **send_payload,
                        "content": None,
                        "embeds": [],
                        "attachments": [],
                    }
                    resp2 = requests.patch(
                        patch_url_fmt.format(msg_id=preview_msg_id),
                        json=patch_payload,
                        timeout=10,
                        **req_kw,
                    )
                    if resp2.status_code < 300:
                        upgrade_ok = True
                        return preview_msg_id
                except Exception:
                    pass
                if not upgrade_ok and not _is_live_discord_blocked(requests.delete):
                    try:
                        requests.delete(
                            delete_url_fmt.format(msg_id=preview_msg_id),
                            timeout=10,
                            **req_kw,
                        )
                    except Exception:
                        pass

        try:
            direct_url = direct_v2_url if is_v2 else post_url
            direct_payload = {**prefix, **send_payload}
            resp = requests.post(direct_url, json=direct_payload, timeout=10, **req_kw)
            if resp.status_code < 300:
                data = resp.json()
                raw_id = data.get("id") if isinstance(data, dict) else None
                if raw_id is not None:
                    return int(raw_id)
        except Exception:
            pass
        return None

    wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
    if wh:
        if _is_live_discord_blocked(requests.post):
            return None
        wh_base = f"https://discord.com/api/v10/webhooks/{wh['id']}/{wh['token']}"
        wh_msg_id = _send_via_transport(
            post_url=f"{wh_base}?wait=true",
            direct_v2_url=f"{wh_base}?wait=true&with_components=true",
            patch_url_fmt=f"{wh_base}/messages/{{msg_id}}?with_components=true",
            delete_url_fmt=f"{wh_base}/messages/{{msg_id}}",
            post_prefix={"username": wh.get("name", "Vulcan")},
        )
        if wh_msg_id is not None:
            return wh_msg_id

    if not token or _is_live_discord_blocked(requests.post):
        return None
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    bot_base = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages"
    return _send_via_transport(
        post_url=bot_base,
        direct_v2_url=bot_base,
        patch_url_fmt=f"{bot_base}/{{msg_id}}",
        delete_url_fmt=f"{bot_base}/{{msg_id}}",
        headers=headers,
    )


def _patch_forge_channel_message(
    msg_id: int,
    payload: dict,
    forge_channel_id: int,
    token: Optional[str],
    db_path: Path | str = FORGE_DB_PATH,
) -> tuple[bool, int]:
    """Patch an existing #forge message using Vulcan's webhook (falling back to bot token for legacy messages)."""
    send_payload, is_v2 = _sanitize_forge_payload(payload)
    wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
    if wh:
        if _is_live_discord_blocked(requests.patch):
            return False, 0
        try:
            wh_url = f"https://discord.com/api/v10/webhooks/{wh['id']}/{wh['token']}/messages/{msg_id}"
            if is_v2:
                wh_url += "?with_components=true"
            resp = requests.patch(wh_url, json=send_payload, timeout=10)
            if resp.status_code < 300:
                return True, resp.status_code
            if resp.status_code == 400:
                return False, 400
            if resp.status_code == 404 and not token:
                return False, 404
        except Exception:
            pass

    if not token or _is_live_discord_blocked(requests.patch):
        return False, 0
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id}"
    resp = requests.patch(url, headers=headers, json=send_payload, timeout=10)
    return (resp.status_code < 300), resp.status_code


def stage_vulcan_worktree_profile(
    worktree_dir: Path | str,
    repo_dir: Optional[Path | str] = None,
    target_files: Optional[list[str]] = None,
    origin_channel_id: Optional[int] = None,
) -> dict:
    """Inject Vulcan's isolated headless builder GEMINI.md, hooks.json, and scoped engineering rules into a worktree.

    Snapshots all pre-existing root instruction files and `.agents/` entries so `restore_vulcan_worktree_profile()`
    can restore the exact pre-run git state before `verify_chunk_worktree()` and `git commit` execute.
    Files explicitly listed in `target_files` are never overwritten or stripped.
    """
    wt = Path(worktree_dir)
    if not wt.exists():
        return {"files": {}, "had_agents_dir": False, "had_rules_dir": False, "staged_rules": []}

    def _strip_dot_slash(p: Any) -> str:
        s = str(p or "").strip()
        while s.startswith("./"):
            s = s[2:]
        return s

    norm_targets = {_strip_dot_slash(f) for f in (target_files or []) if _strip_dot_slash(f)}
    root_doc_names = {"GEMINI.md", "AGENTS.md", "agents.md"}
    root_docs_targeted = bool(norm_targets & root_doc_names)

    eff_repo_str = str(Path(repo_dir or wt).resolve())
    is_baseball = (
        eff_repo_str.startswith("/baseball")
        or (origin_channel_id is not None and int(origin_channel_id) == BASEBALL_CHANNEL_ID)
        or is_ivy_container()
    )
    allowed_rules = set(VULCAN_CORE_RULES) | (set(VULCAN_BASEBALL_RULES) if is_baseball else set())

    had_agents_dir = (wt / ".agents").exists()
    had_rules_dir = (wt / ".agents" / "rules").exists()
    had_hooks_dir = (wt / ".agents" / "hooks").exists()
    files_snap: dict[str, dict] = {}

    def _record_snap(rel_p: str) -> None:
        if (
            rel_p in files_snap
            or rel_p in norm_targets
            or any(t.endswith("/" + rel_p) for t in norm_targets)
        ):
            return
        if root_docs_targeted and rel_p in ("GEMINI.md", "AGENTS.md", "agents.md", "AGY.md"):
            return
        p = wt / rel_p
        try:
            if p.is_symlink():
                files_snap[rel_p] = {"state": "symlink", "target": os.readlink(p)}
            elif p.is_file():
                files_snap[rel_p] = {"state": "file", "bytes": p.read_bytes(), "mode": p.stat().st_mode}
            else:
                files_snap[rel_p] = {"state": "absent"}
        except Exception:
            files_snap[rel_p] = {"state": "absent"}

    hook_script_names = ("batch_guard.py", "search_guard.py", "time_context.py")
    for rdoc in ("GEMINI.md", "AGENTS.md", "agents.md", "AGY.md", ".agents/hooks.json"):
        _record_snap(rdoc)
    for hname in hook_script_names:
        _record_snap(f".agents/hooks/{hname}")

    rules_dir = wt / ".agents" / "rules"
    if rules_dir.exists() and rules_dir.is_dir():
        for entry in rules_dir.iterdir():
            if entry.is_file() or entry.is_symlink():
                _record_snap(f".agents/rules/{entry.name}")

    for rname in allowed_rules:
        _record_snap(f".agents/rules/{rname}")

    # 1. Stage Vulcan's headless builder GEMINI.md / AGENTS.md / agents.md
    if not root_docs_targeted:
        vulcan_md = DEFAULT_VULCAN_GEMINI_MD
        for cand_p in VULCAN_PROFILE_PATHS:
            if cand_p.exists() and cand_p.is_file():
                try:
                    vulcan_md = cand_p.read_text(encoding="utf-8")
                    break
                except Exception:
                    pass

        # Preserve repository-native instruction docs (e.g. external repos' AGENTS.md)
        preserved_blocks: list[str] = []
        seen_preserved: set[str] = set()
        zero_ivy_vulcan_markers = (
            "# Zero (",
            "You are **Zero**",
            "# Ivy (",
            "You are **Ivy**",
            "# Vulcan (",
        )
        for rdoc in ("AGENTS.md", "GEMINI.md", "agents.md"):
            p = wt / rdoc
            raw_text = ""
            try:
                if p.exists() and p.is_file():
                    raw_text = p.read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                raw_text = ""
            if not raw_text:
                continue
            if any(marker in raw_text for marker in zero_ivy_vulcan_markers):
                continue
            if raw_text not in seen_preserved:
                seen_preserved.add(raw_text)
                preserved_blocks.append(raw_text)
        if preserved_blocks:
            vulcan_md = (
                vulcan_md.rstrip()
                + "\n\n---\n\n# Repository-Specific Instructions (Preserved from Repo AGENTS.md)\n\n"
                + "\n\n".join(preserved_blocks)
                + "\n"
            )

        for rdoc in ("GEMINI.md", "AGENTS.md", "agents.md"):
            p = wt / rdoc
            try:
                if p.is_symlink() or p.is_file():
                    p.unlink()
                p.write_text(vulcan_md, encoding="utf-8")
            except Exception:
                pass

    # 2. Ensure .agents/hooks.json and .agents/hooks/*.py are staged (so relative 'python hooks/batch_guard.py' works in repos without tracked .agents/hooks/)
    if ".agents/hooks.json" not in norm_targets:
        for hooks_src in (
            WORKSPACE_DIR / ".agents" / "hooks.json",
            Path("/opt/zero/workspace/.agents/hooks.json"),
        ):
            if hooks_src.exists() and hooks_src.is_file():
                try:
                    (wt / ".agents").mkdir(parents=True, exist_ok=True)
                    hp = wt / ".agents" / "hooks.json"
                    if hp.is_symlink() or hp.is_file():
                        hp.unlink()
                    hp.write_bytes(hooks_src.read_bytes())
                except Exception:
                    pass
                break

    hooks_dir = wt / ".agents" / "hooks"
    hook_search_dirs = (
        WORKSPACE_DIR / ".agents" / "hooks",
        Path("/opt/zero/workspace/.agents/hooks"),
    )
    for hname in hook_script_names:
        rel_h = f".agents/hooks/{hname}"
        if rel_h in norm_targets:
            continue
        dest_h = wt / rel_h
        for hdir in hook_search_dirs:
            src_h = hdir / hname
            if src_h.exists() and src_h.is_file():
                try:
                    hooks_dir.mkdir(parents=True, exist_ok=True)
                    if dest_h.is_symlink() or dest_h.is_file():
                        dest_h.unlink()
                    dest_h.write_bytes(src_h.read_bytes())
                except Exception:
                    pass
                break

    # 3. Scope .agents/rules/ to Vulcan engineering rules (+ baseball invariants when applicable),
    # while preserving custom repository-native rules in external repos.
    rule_search_dirs = (
        WORKSPACE_DIR / ".agents" / "rules",
        Path("/opt/zero/workspace/.agents/rules"),
        Path("/baseball/data/vulcan_baseball_rules"),
    )
    known_zero_ivy_rules: set[str] = set(VULCAN_CORE_RULES) | set(VULCAN_BASEBALL_RULES)
    for sdir in rule_search_dirs:
        if sdir.exists() and sdir.is_dir():
            try:
                for r_entry in sdir.iterdir():
                    if r_entry.is_file() or r_entry.is_symlink():
                        known_zero_ivy_rules.add(r_entry.name)
            except Exception:
                pass

    rules_dir.mkdir(parents=True, exist_ok=True)
    for entry in list(rules_dir.iterdir()):
        rel_e = f".agents/rules/{entry.name}"
        if entry.name in allowed_rules or rel_e in norm_targets:
            continue
        is_zero_ivy_symlink = False
        if entry.is_symlink():
            try:
                link_target = str(os.readlink(entry))
                is_zero_ivy_symlink = link_target.startswith(("/workspace/", "/opt/zero/")) or link_target in ("/workspace", "/opt/zero")
            except Exception:
                pass
        if entry.name in known_zero_ivy_rules or is_zero_ivy_symlink:
            try:
                if entry.is_symlink() or entry.is_file():
                    entry.unlink()
            except Exception:
                pass

    staged_rules: list[str] = []
    for rname in sorted(allowed_rules):
        rel_r = f".agents/rules/{rname}"
        if rel_r in norm_targets:
            staged_rules.append(rname)
            continue
        dest_r = wt / rel_r
        for sdir in rule_search_dirs:
            src_r = sdir / rname
            if src_r.exists() and src_r.is_file():
                try:
                    if dest_r.is_symlink() or dest_r.is_file():
                        dest_r.unlink()
                    dest_r.write_bytes(src_r.read_bytes())
                    staged_rules.append(rname)
                except Exception:
                    pass
                break

    return {
        "files": files_snap,
        "had_agents_dir": had_agents_dir,
        "had_rules_dir": had_rules_dir,
        "had_hooks_dir": had_hooks_dir,
        "staged_rules": staged_rules,
        "is_baseball": is_baseball,
    }


def restore_vulcan_worktree_profile(worktree_dir: Path | str, snapshot: dict) -> None:
    """Restore a worktree's pre-existing instruction files and `.agents/` directory after Vulcan finishes."""
    wt = Path(worktree_dir)
    if not wt.exists() or not isinstance(snapshot, dict):
        return

    files_snap: dict[str, dict] = snapshot.get("files") or {}
    for rel_p, info in files_snap.items():
        p = wt / rel_p
        state = info.get("state", "absent")
        try:
            if p.is_symlink() or p.is_file():
                p.unlink()
            if state == "symlink":
                p.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(info["target"], p)
            elif state == "file":
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(info["bytes"])
                if "mode" in info:
                    os.chmod(p, int(info["mode"]) & 0o777)
        except Exception:
            pass

    hooks_dir = wt / ".agents" / "hooks"
    if not snapshot.get("had_hooks_dir") and hooks_dir.exists():
        try:
            shutil.rmtree(hooks_dir / "__pycache__", ignore_errors=True)
            if not any(hooks_dir.iterdir()):
                hooks_dir.rmdir()
        except Exception:
            pass

    rules_dir = wt / ".agents" / "rules"
    if not snapshot.get("had_rules_dir") and rules_dir.exists():
        try:
            if not any(rules_dir.iterdir()):
                rules_dir.rmdir()
        except Exception:
            pass

    agents_dir = wt / ".agents"
    if not snapshot.get("had_agents_dir") and agents_dir.exists():
        try:
            if not any(agents_dir.iterdir()):
                agents_dir.rmdir()
        except Exception:
            pass


def _get_repo_default_branch(repo_dir: Path | str) -> str:
    """Detect the active or default branch ('main', 'master', or 'dev') for a git repository."""
    rp = Path(repo_dir)
    try:
        sym = subprocess.run(
            ["git", "symbolic-ref", "--short", "HEAD"],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=5,
        )
        branch = sym.stdout.strip()
        if sym.returncode == 0 and branch and not branch.startswith("forge/"):
            return branch
    except Exception:
        pass
    for cand in ("main", "master", "dev"):
        chk = subprocess.run(
            ["git", "rev-parse", "--verify", f"origin/{cand}"],
            cwd=str(rp),
            capture_output=True,
            timeout=5,
        )
        if chk.returncode == 0:
            return cand
    return "main"


# ---------------------------------------------------------------------------
# 1. SQLite WAL Database Initialization & Idempotent Schema Migrations
# ---------------------------------------------------------------------------

def get_db_connection(db_path: Path | str = FORGE_DB_PATH) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with busy timeout and foreign keys enabled, healing broken symlinks."""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink() and not p.exists():
        try:
            p.unlink()
        except OSError:
            pass
    try:
        conn = sqlite3.connect(str(p), timeout=10.0)
    except sqlite3.OperationalError:
        if p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    """Idempotently add a column to an existing SQLite table if missing."""
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_forge_db(db_path: Path | str = FORGE_DB_PATH) -> None:
    """Initialize all FORGE tables, columns, and indexes idempotently."""
    with get_db_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS forge_builds (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                objective TEXT NOT NULL DEFAULT '',
                repo TEXT NOT NULL DEFAULT '/workspace',
                tier INTEGER NOT NULL DEFAULT 2,
                touches_core_bridge INTEGER NOT NULL DEFAULT 0,
                origin_channel_id INTEGER NOT NULL,
                origin_thread_id INTEGER,
                origin_conv_id TEXT,
                forge_message_id INTEGER,
                fact_sheet_json TEXT NOT NULL DEFAULT '[]',
                shared_context_json TEXT NOT NULL DEFAULT '[]',
                propagate_branches_json TEXT NOT NULL DEFAULT '[]',
                plan_json TEXT NOT NULL DEFAULT '{}',
                retry_of_build_id TEXT NOT NULL DEFAULT '',
                retry_root_build_id TEXT NOT NULL DEFAULT '',
                retry_reason TEXT NOT NULL DEFAULT '',
                requeue_depth INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'queued',
                tokens_json TEXT NOT NULL DEFAULT '{}',
                total_tokens INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS forge_chunks (
                id TEXT PRIMARY KEY,
                build_id TEXT NOT NULL REFERENCES forge_builds(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                repo TEXT NOT NULL DEFAULT '',
                worker_model TEXT NOT NULL DEFAULT 'gemini-4-neon-medium',
                target_files_json TEXT NOT NULL DEFAULT '[]',
                target_symbols_json TEXT NOT NULL DEFAULT '[]',
                shared_context_json TEXT NOT NULL DEFAULT '[]',
                prohibited_files_json TEXT NOT NULL DEFAULT '[]',
                instructions TEXT NOT NULL,
                verification_cmd TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                attempt_count INTEGER NOT NULL DEFAULT 0,
                pr_number INTEGER,
                branch_name TEXT,
                target_branch TEXT NOT NULL DEFAULT '',
                diff_stat TEXT NOT NULL DEFAULT '',
                live_status TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                attempt_ledger_json TEXT NOT NULL DEFAULT '[]',
                tokens_json TEXT NOT NULL DEFAULT '{}',
                total_tokens INTEGER NOT NULL DEFAULT 0,
                started_at REAL,
                completed_at REAL,
                UNIQUE(build_id, chunk_index)
            );

            CREATE TABLE IF NOT EXISTS forge_decisions (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                handler_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                is_private INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL,
                executing_started_at REAL,
                post_claimed_at REAL,
                resolved_at REAL,
                receipt_text TEXT NOT NULL DEFAULT '',
                wake_prompt TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS forge_jobs (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                command TEXT NOT NULL,
                cwd TEXT NOT NULL DEFAULT '/workspace',
                channel TEXT NOT NULL DEFAULT 'zero-chat',
                origin_conv_id TEXT,
                timeout INTEGER NOT NULL DEFAULT 3600,
                status TEXT NOT NULL DEFAULT 'starting',
                worker_pid INTEGER,
                child_pid INTEGER,
                exit_code INTEGER,
                log_file TEXT NOT NULL DEFAULT '',
                forge_message_id INTEGER,
                notify_on_success INTEGER NOT NULL DEFAULT 1,
                synthesize INTEGER NOT NULL DEFAULT 1,
                start_time REAL NOT NULL,
                end_time REAL,
                duration_seconds REAL
            );

            CREATE INDEX IF NOT EXISTS idx_forge_builds_status ON forge_builds(status);
            CREATE INDEX IF NOT EXISTS idx_forge_chunks_build_status ON forge_chunks(build_id, status);
            CREATE INDEX IF NOT EXISTS idx_forge_decisions_status ON forge_decisions(status, expires_at);
            CREATE INDEX IF NOT EXISTS idx_forge_jobs_status ON forge_jobs(status);
            """
        )
        # Idempotent v1.1 migrations for existing forge.db files
        _ensure_column(conn, "forge_builds", "objective", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_builds", "shared_context_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_builds", "propagate_branches_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_builds", "plan_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "forge_builds", "retry_of_build_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_builds", "retry_root_build_id", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_builds", "retry_reason", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_builds", "requeue_depth", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "forge_builds", "tokens_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "forge_builds", "total_tokens", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "forge_chunks", "repo", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_chunks", "target_symbols_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_chunks", "shared_context_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_chunks", "live_status", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_chunks", "attempt_ledger_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_chunks", "depends_on_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "forge_chunks", "target_branch", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "forge_chunks", "tokens_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(conn, "forge_chunks", "total_tokens", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "forge_decisions", "executing_started_at", "REAL")
        _ensure_column(conn, "forge_decisions", "post_claimed_at", "REAL")
        _ensure_column(conn, "forge_decisions", "wake_prompt", "TEXT NOT NULL DEFAULT ''")


# Initialize schema on import (tolerating broken symlinks or read-only mounts)
try:
    init_forge_db()
except Exception as _init_db_err:
    print(f"[FORGE] Warning initializing forge DB at {FORGE_DB_PATH}: {_init_db_err}", file=sys.stderr)


def consolidate_legacy_forge_db(
    primary_db_path: Optional[Path | str] = None,
    legacy_db_path: Optional[Path | str] = None,
) -> dict:
    """Migrate missing rows from legacy_db into primary_db and replace legacy_db with a symlink."""
    primary = Path(FORGE_DB_PATH if primary_db_path is None else primary_db_path)
    legacy = Path((DATA_DIR / "forge.db") if legacy_db_path is None else legacy_db_path)

    if not _is_temp_path(legacy):
        if _is_temp_path(primary):
            return {"migrated_rows": {}, "symlinked": False, "status": "refused_temp_primary"}
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("FORGE_ALLOW_PROD_IN_TESTS") != "1":
            return {"migrated_rows": {}, "symlinked": False, "status": "refused_pytest_prod_legacy"}

    if not primary.exists() or not legacy.exists():
        return {"migrated_rows": {}, "symlinked": False, "status": "missing_db"}

    if legacy.is_symlink():
        return {"migrated_rows": {}, "symlinked": False, "status": "already_symlink"}

    try:
        if primary.resolve() == legacy.resolve():
            return {"migrated_rows": {}, "symlinked": False, "status": "same_file"}
    except Exception:
        return {"migrated_rows": {}, "symlinked": False, "status": "resolve_error"}

    tables = ("forge_builds", "forge_chunks", "forge_jobs", "forge_decisions")
    init_forge_db(primary)

    migrated_rows: dict[str, int] = {}
    legacy_conn = sqlite3.connect(str(legacy), timeout=10.0)
    primary_conn = sqlite3.connect(str(primary), timeout=10.0)
    try:
        primary_conn.execute("PRAGMA foreign_keys=OFF;")
        legacy_tables = {
            r[0] for r in legacy_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        primary_tables = {
            r[0] for r in primary_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        for table in tables:
            if table not in legacy_tables or table not in primary_tables:
                continue
            leg_cols = [r[1] for r in legacy_conn.execute(f"PRAGMA table_info({table})").fetchall()]
            pri_cols = [r[1] for r in primary_conn.execute(f"PRAGMA table_info({table})").fetchall()]
            common = [c for c in leg_cols if c in pri_cols]
            if not common:
                continue
            col_str = ", ".join(f'"{c}"' for c in common)
            placeholders = ", ".join("?" for _ in common)
            rows = legacy_conn.execute(f"SELECT {col_str} FROM {table}").fetchall()
            if rows:
                cur = primary_conn.executemany(
                    f"INSERT OR IGNORE INTO {table} ({col_str}) VALUES ({placeholders})",
                    rows,
                )
                migrated_rows[table] = cur.rowcount
            else:
                migrated_rows[table] = 0

        primary_conn.commit()
        try:
            legacy_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except Exception:
            pass
    finally:
        legacy_conn.close()
        primary_conn.close()

    try:
        # Only replace legacy (/workspace/data/forge.db) with a symlink if primary is NOT a container-local /baseball/data path
        # unless /baseball is explicitly mounted across all containers, so peer containers (e.g. discord-vulcan-agent)
        # that only mount /workspace never encounter a dangling symlink to /baseball/data/forge.db.
        resolved_primary = primary.resolve()
        if str(resolved_primary).startswith("/baseball/"):
            return {
                "migrated_rows": migrated_rows,
                "symlinked": False,
                "primary": str(resolved_primary),
                "legacy": str(legacy),
                "status": "migrated_kept_both",
            }
        legacy.unlink()
    except FileNotFoundError:
        pass
    for sidecar in (Path(f"{legacy}-wal"), Path(f"{legacy}-shm")):
        try:
            sidecar.unlink(missing_ok=True)
        except Exception:
            pass

    legacy.symlink_to(primary.resolve())
    return {
        "migrated_rows": migrated_rows,
        "symlinked": True,
        "primary": str(primary.resolve()),
        "legacy": str(legacy),
    }


def _now_pt_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).astimezone(PT_TZ)
    return dt.strftime("%Y-%m-%d %I:%M:%S %p PT")


def _format_duration(seconds: float) -> str:
    secs = int(seconds)
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    rem_secs = secs % 60
    if mins < 60:
        return f"{mins}m {rem_secs}s"
    hours = mins // 60
    rem_mins = mins % 60
    return f"{hours}h {rem_mins}m {rem_secs}s"


def _is_pid_running(pid: Optional[int]) -> bool:
    if not pid or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ProcessLookupError):
        return False


# ---------------------------------------------------------------------------
# 2. Pillar 1: Activity-Renewed Lease & 4-Signal Heartbeat Engine
# ---------------------------------------------------------------------------

class HeartbeatTracker:
    """Tracks disk mtime/size across SDK tasks and spawned child subagent transcripts for an active turn."""

    _CONV_ID_JSON_RE = re.compile(r'"(?:conversationId|conversation_id)"\s*:\s*"([A-Za-z0-9_-]+)"')
    _CONV_ID_KV_RE = re.compile(r'\b(?:conversationId|conversation_id)\s*[:=]\s*([A-Za-z0-9_-]+)')

    def __init__(
        self,
        conv_id: Optional[str] = None,
        brain_dir: Path | str = DEFAULT_BRAIN_DIR,
        baseline_step_index: int = -1,
    ):
        self.conv_id = conv_id
        self.brain_dir = Path(brain_dir)
        self.baseline_step_index: int = int(baseline_step_index)
        self.last_disk_signature: tuple[int, float, int] = (0, 0.0, 0)
        self.last_progress_time: float = time.time()
        self._has_subagents: bool = False
        self._subagent_conv_ids: set[str] = set()
        self._pending_subagent_calls: int = 0
        self._last_transcript_offset: int = 0
        self._last_transcript_cid: Optional[str] = conv_id
        self._subagent_scan_interval: float = 30.0
        self._last_subagent_scan_ts: float = 0.0
        self._cached_subagent_sig: tuple[int, float, int] = (0, 0.0, 0)

    def _extract_child_conv_ids_from_text(self, text: str, parent_cid: str) -> list[str]:
        found: list[str] = []
        for match in self._CONV_ID_JSON_RE.findall(text):
            if match and match != parent_cid and match not in found:
                found.append(match)
        if not found:
            for match in self._CONV_ID_KV_RE.findall(text):
                if match and match != parent_cid and match not in found:
                    found.append(match)
        return found

    def _check_transcript_has_subagents(self, conv_path: Path, cid: str) -> bool:
        """Incrementally parse newly appended transcript lines after baseline_step_index for child subagent IDs."""
        if getattr(self, "_last_transcript_cid", cid) != cid:
            self._has_subagents = False
            self._subagent_conv_ids = set()
            self._pending_subagent_calls = 0
            self._last_transcript_offset = 0
            self._last_transcript_cid = cid
            self._last_subagent_scan_ts = 0.0
            self._cached_subagent_sig = (0, 0.0, 0)

        transcript_file = conv_path / "logs" / "transcript.jsonl"
        if not transcript_file.exists():
            return False

        baseline_step = int(getattr(self, "baseline_step_index", -1))
        if not hasattr(self, "_subagent_conv_ids"):
            self._subagent_conv_ids = set()
        if not hasattr(self, "_pending_subagent_calls"):
            self._pending_subagent_calls = 0

        try:
            st_size = transcript_file.stat().st_size
            offset = getattr(self, "_last_transcript_offset", 0)
            if st_size < offset:
                offset = 0
                self._has_subagents = False
                self._subagent_conv_ids = set()
                self._pending_subagent_calls = 0
            if st_size > offset:
                max_read_bytes = 1048576
                with open(transcript_file, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(max_read_bytes)
                if chunk:
                    # Process only complete newline-terminated lines when truncated mid-read
                    if len(chunk) == max_read_bytes and (offset + len(chunk)) < st_size:
                        last_nl = chunk.rfind(b"\n")
                        if last_nl != -1:
                            chunk = chunk[: last_nl + 1]
                    self._last_transcript_offset = offset + len(chunk)
                    for raw_line in chunk.splitlines():
                        line_s = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line_s:
                            continue
                        try:
                            entry = json.loads(line_s)
                        except Exception:
                            continue
                        if not isinstance(entry, dict):
                            continue

                        raw_step = entry.get("step_index")
                        if raw_step is not None:
                            try:
                                if int(raw_step) <= baseline_step:
                                    continue
                            except (TypeError, ValueError):
                                pass
                        elif baseline_step >= 0:
                            continue

                        entry_type = str(entry.get("type") or "").upper()
                        if entry_type == "USER_INPUT":
                            continue

                        if entry_type == "PLANNER_RESPONSE":
                            tool_calls = entry.get("tool_calls") or []
                            if isinstance(tool_calls, list):
                                for tc in tool_calls:
                                    if isinstance(tc, dict) and tc.get("name") == "invoke_subagent":
                                        self._pending_subagent_calls += 1
                                        for k in ("conversationId", "conversation_id"):
                                            val = tc.get(k)
                                            if isinstance(val, str) and val and val != cid:
                                                self._subagent_conv_ids.add(val)
                                        tc_res = tc.get("result")
                                        if isinstance(tc_res, dict):
                                            for k in ("conversationId", "conversation_id"):
                                                val = tc_res.get(k)
                                                if isinstance(val, str) and val and val != cid:
                                                    self._subagent_conv_ids.add(val)
                                        elif isinstance(tc_res, str):
                                            for child_id in self._extract_child_conv_ids_from_text(tc_res, cid):
                                                self._subagent_conv_ids.add(child_id)
                            continue

                        if entry_type == "SYSTEM_MESSAGE":
                            continue

                        # Tool result / GENERIC line carrying spawned subagent conversationId
                        if str(entry.get("status") or "").upper() == "ERROR":
                            continue

                        content_str = entry.get("content") if isinstance(entry.get("content"), str) else ""
                        is_subagent_spawn_msg = "Created the following subagent" in content_str
                        is_invoke_result = str(entry.get("name") or "") == "invoke_subagent"

                        if not (is_subagent_spawn_msg or is_invoke_result or self._pending_subagent_calls > 0):
                            continue

                        matched_ids: list[str] = []
                        for k in ("conversationId", "conversation_id"):
                            val = entry.get(k)
                            if isinstance(val, str) and val and val != cid and val not in matched_ids:
                                matched_ids.append(val)
                        if content_str and (
                            is_subagent_spawn_msg
                            or is_invoke_result
                            or ("conversationId" in content_str or "conversation_id" in content_str)
                        ):
                            for child_id in self._extract_child_conv_ids_from_text(content_str, cid):
                                if child_id not in matched_ids:
                                    matched_ids.append(child_id)

                        if matched_ids:
                            for child_id in matched_ids:
                                self._subagent_conv_ids.add(child_id)
                            if self._pending_subagent_calls > 0:
                                self._pending_subagent_calls = max(0, self._pending_subagent_calls - len(matched_ids))
            else:
                self._last_transcript_offset = offset
        except OSError:
            pass

        self._has_subagents = bool(self._subagent_conv_ids)
        return self._has_subagents

    def compute_disk_signature(self, conv_id: Optional[str] = None) -> tuple[int, float, int]:
        """Compute (file_count, max_mtime, total_bytes) across SDK task logs, messages, and spawned child subagents."""
        cid = conv_id or self.conv_id
        if not cid:
            return (0, 0.0, 0)

        file_count = 0
        max_mtime = 0.0
        total_bytes = 0

        conv_path = self.brain_dir / str(cid) / ".system_generated"
        for subdir, pattern in (("tasks", "*.log"), ("messages", "*.json"), ("logs", "*.jsonl")):
            target_dir = conv_path / subdir
            if not target_dir.exists():
                continue
            for entry in target_dir.glob(pattern):
                try:
                    st = entry.stat()
                    file_count += 1
                    if st.st_mtime > max_mtime:
                        max_mtime = st.st_mtime
                    total_bytes += st.st_size
                except OSError:
                    continue

        # Strictly inspect ONLY child subagent conversation directories explicitly spawned by invoke_subagent
        # after baseline_step_index in this conversation's transcript (never scanning unrelated brain_dir sessions).
        now = time.time()
        should_scan_subagents = self._check_transcript_has_subagents(conv_path, str(cid))

        if should_scan_subagents and self._subagent_conv_ids and self.brain_dir.exists():
            sub_count = 0
            sub_max_mtime = 0.0
            sub_bytes = 0
            for child_cid in sorted(self._subagent_conv_ids):
                sub_log = self.brain_dir / child_cid / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    if sub_log.exists():
                        st = sub_log.stat()
                        if (now - st.st_mtime) <= 600.0:
                            sub_count += 1
                            if st.st_mtime > sub_max_mtime:
                                sub_max_mtime = st.st_mtime
                            sub_bytes += st.st_size
                except OSError:
                    continue
            self._cached_subagent_sig = (sub_count, sub_max_mtime, sub_bytes)
            self._last_subagent_scan_ts = now

            file_count += sub_count
            if sub_max_mtime > max_mtime:
                max_mtime = sub_max_mtime
            total_bytes += sub_bytes

        return (file_count, max_mtime, total_bytes)

    def poll_disk_progress(self, conv_id: Optional[str] = None) -> bool:
        """Return True if SDK task logs, message files, or subagent transcripts grew since last check."""
        sig = self.compute_disk_signature(conv_id=conv_id)
        if sig != (0, 0.0, 0) and sig != self.last_disk_signature:
            prev_files, prev_mtime, prev_bytes = self.last_disk_signature
            self.last_disk_signature = sig
            # First initialization baselines the tracker without claiming a fake delta unless recent (<15s)
            if prev_files == 0 and (time.time() - sig[1]) > 15.0:
                return False
            self.last_progress_time = time.time()
            return True
        return False


def check_runaway_tool_loop(
    conv_id: Optional[str],
    brain_dir: Path | str = DEFAULT_BRAIN_DIR,
    threshold: int = 3,
) -> tuple[bool, str]:
    """Detect if the active turn has executed `threshold` consecutive identical failing tool calls."""
    if not conv_id:
        return False, ""
    tpath = Path(brain_dir) / str(conv_id) / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.exists():
        return False, ""

    try:
        tail_bytes = 131072
        with open(tpath, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            seek_pos = max(0, size - tail_bytes)
            f.seek(seek_pos)
            raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        if seek_pos > 0 and lines:
            lines = lines[1:]
        lines = lines[-40:]
    except Exception:
        return False, ""

    tool_signatures: list[str] = []
    error_count = 0

    for line in reversed(lines):
        line_s = line.strip()
        if not line_s:
            continue
        try:
            d = json.loads(line_s)
        except Exception:
            continue
        stype = d.get("type", "")
        source = d.get("source", "")
        if stype in ("USER_INPUT", "CHECKPOINT") or source in ("USER_EXPLICIT", "USER"):
            break
        if stype == "PLANNER_RESPONSE" and d.get("tool_calls"):
            calls = d.get("tool_calls", [])
            sig = json.dumps(calls, sort_keys=True)
            tool_signatures.append(sig)
            if len(tool_signatures) >= threshold:
                break
        elif stype in ("GENERIC", "tool"):
            content = str(d.get("content", ""))
            if "Command exited with code" in content and "Command exited with code 0" not in content:
                error_count += 1
            elif "Traceback (most recent call last)" in content or "Error:" in content:
                error_count += 1

    if len(tool_signatures) >= threshold and len(set(tool_signatures[:threshold])) == 1 and error_count >= threshold:
        return True, f"Runaway tool loop detected ({threshold} identical failing tool calls)"
    return False, ""


# ---------------------------------------------------------------------------
# 3. Pillar 2: FORGE Build Queue, Symbol Pre-Hydration & Spec Validation
# ---------------------------------------------------------------------------

_EXPLICIT_LINE_RANGE_RE = re.compile(
    r"^(?:[A-Za-z0-9_.]+\s*:\s*)?[Ll]?(\d+)(?:\s*[-–]\s*[Ll]?(\d+))?$"
)
_PARENTHETICAL_LINE_RANGE_RE = re.compile(
    r"^.*?\(\s*(?:(?:lines?|around\s+lines?|[Ll])\s*(\d+)(?:\s*[-–]\s*(?:lines?|[Ll])?\s*(\d+))?|(\d+)\s*[-–]\s*(\d+))\s*\)$",
    re.IGNORECASE,
)
_INSTRUCTION_LINE_REF_RE = re.compile(
    r"(?:\b(?:lines?|around\s+lines?)\s+[Ll]?(\d+)(?:\s*[-–]\s*[Ll]?(\d+))?\b|\bL(\d+)\s*[-–]\s*L?(\d+)\b)",
    re.IGNORECASE,
)


def extract_symbol_snippet(
    file_path: Path | str,
    symbol_name: str,
    max_lines: int = 90,
) -> str:
    """Extract a line-numbered AST, explicit line-range ('1980-2020' / 'sym:1980-2020'), or regex snippet from `file_path`."""
    p = Path(file_path)
    if not p.exists() or not p.is_file():
        return ""
    try:
        src = p.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""

    lines = src.splitlines()
    if not lines:
        return ""

    sym_clean = str(symbol_name or "").strip()
    if not sym_clean:
        return ""

    # 0. Parenthetical line-range lookup (e.g. "BIGModelSuite.predict_pitcher (lines 1643-1653)", "func (L120-L150)")
    m_paren = _PARENTHETICAL_LINE_RANGE_RE.match(sym_clean)
    if m_paren:
        g1 = m_paren.group(1) or m_paren.group(3)
        g2 = m_paren.group(2) or m_paren.group(4)
        l_start = max(1, int(g1))
        l_end = max(l_start, int(g2)) if g2 else l_start
        start_idx = max(0, l_start - 1)
        end_idx = min(len(lines), max(start_idx + 1, min(l_end, start_idx + max_lines)))
        if start_idx < len(lines):
            return "\n".join(f"{i + 1:4d}: {lines[i]}" for i in range(start_idx, end_idx))
        return ""

    # 1. Explicit line-range or line-number lookup (e.g. "1980-2020", "L1985-L2012", "func:1980-2020")
    m_range = _EXPLICIT_LINE_RANGE_RE.match(sym_clean)
    if m_range:
        l_start = max(1, int(m_range.group(1)))
        l_end = max(l_start, int(m_range.group(2))) if m_range.group(2) else l_start
        pad = 8 if l_end > l_start else 15
        start_idx = max(0, l_start - 1 - pad)
        end_idx = min(len(lines), max(start_idx + 1, min(l_end + pad, start_idx + max_lines)))
        if start_idx < len(lines):
            return "\n".join(f"{i + 1:4d}: {lines[i]}" for i in range(start_idx, end_idx))
        return ""

    # 2. Try Python AST lookup for exact class/function/method boundaries
    if p.suffix == ".py":
        try:
            tree = ast.parse(src)
            target_part = sym_clean.split(".")[-1]
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name == sym_clean or node.name == target_part:
                        start_idx = max(0, (getattr(node, "lineno", 1) or 1) - 1)
                        end_lineno = getattr(node, "end_lineno", start_idx + 35) or (start_idx + 35)
                        end_idx = min(len(lines), start_idx + max_lines, end_lineno)
                        numbered = [f"{i + 1:4d}: {lines[i]}" for i in range(start_idx, end_idx)]
                        if end_lineno > end_idx:
                            numbered.append(f"      ... ({end_lineno - end_idx} more lines in {node.name})")
                        return "\n".join(numbered)
        except Exception:
            pass

    # 2. Fallback to regex/substring search with surrounding context
    pattern = re.compile(rf"\b{re.escape(sym_clean.split('.')[-1])}\b")
    for idx, line in enumerate(lines):
        if pattern.search(line):
            start_idx = max(0, idx - 3)
            end_idx = min(len(lines), idx + min(max_lines, 35))
            numbered = [f"{i + 1:4d}: {lines[i]}" for i in range(start_idx, end_idx)]
            return "\n".join(numbered)

    return ""


def _deduplicate_fact_sheet_against_instructions(fact_sheet: list[str], instructions: str) -> list[str]:
    """Deduplicate long fact_sheet items that copy-paste the chunk instructions verbatim (>65% word overlap)."""
    if not fact_sheet or not instructions:
        return list(fact_sheet or [])
    instr_words = set(re.findall(r"[a-zA-Z0-9_]{4,}", instructions.lower()))
    if not instr_words:
        return list(fact_sheet)

    deduped: list[str] = []
    for fact in fact_sheet:
        f_str = str(fact or "").strip()
        if not f_str:
            continue
        if len(f_str) > 220:
            f_words = set(re.findall(r"[a-zA-Z0-9_]{4,}", f_str.lower()))
            overlap = len(f_words & instr_words) / max(1, len(f_words)) if f_words else 0.0
            if f_str in instructions or (len(f_words) >= 25 and overlap >= 0.65):
                first_line = f_str.splitlines()[0].strip()
                summary = first_line[:220] if len(first_line) > 15 else f_str[:180]
                deduped.append(f"{summary} *(full specification in Implementation Instructions below)*")
                continue
        deduped.append(f_str)
    return deduped


def _extract_instruction_line_slices(
    instructions: str,
    target_files: list[str],
    search_roots: list[Path],
    existing_blocks: list[str],
) -> list[str]:
    """Auto-hydrate line windows cited in `instructions` (e.g. 'around L1985-L2012', 'lines 2395-2420') on target_files."""
    if not instructions or not target_files:
        return []

    non_test_files = [
        f for f in target_files
        if not Path(f).name.startswith("test_") and not Path(f).name.endswith("_test.py") and Path(f).name.lower() != "readme.md"
    ]
    default_file = non_test_files[0] if len(non_test_files) == 1 else (target_files[0] if len(target_files) == 1 else None)

    raw_windows: list[tuple[str, int, int]] = []
    for m in _INSTRUCTION_LINE_REF_RE.finditer(instructions):
        l1 = int(m.group(1) or m.group(3))
        l2 = int(m.group(2) or m.group(4) or l1)
        if l1 < 1 or l2 < l1 or (l2 - l1) > 250:
            continue
        ctx_before = instructions[max(0, m.start() - 180):m.start()]
        ctx_after = instructions[m.end():min(len(instructions), m.end() + 80)]
        matched_file: Optional[str] = None
        best_pos = -1
        for tf in target_files:
            bname = Path(tf).name
            pos = max(ctx_before.rfind(tf), ctx_before.rfind(bname))
            if pos > best_pos:
                best_pos = pos
                matched_file = tf
        if not matched_file:
            for tf in target_files:
                bname = Path(tf).name
                if tf in ctx_after or bname in ctx_after:
                    matched_file = tf
                    break
        if not matched_file:
            matched_file = default_file
        if matched_file:
            raw_windows.append((matched_file, l1, l2))

    if not raw_windows:
        return []

    # Merge nearby/overlapping windows per file
    merged: list[tuple[str, int, int]] = []
    for rel_f, s_line, e_line in sorted(raw_windows, key=lambda x: (x[0], x[1], x[2])):
        if merged and merged[-1][0] == rel_f and s_line <= (merged[-1][2] + 20):
            prev_f, prev_s, prev_e = merged[-1]
            merged[-1] = (prev_f, prev_s, max(prev_e, e_line))
        else:
            merged.append((rel_f, s_line, e_line))

    existing_text = "\n".join(existing_blocks)
    auto_blocks: list[str] = []
    for rel_f, s_line, e_line in merged[:4]:
        # Skip if start line is already visible in existing hydrated blocks
        if f"{s_line:4d}:" in existing_text and f"{e_line:4d}:" in existing_text:
            continue
        for root in search_roots:
            cand_p = (root / rel_f).resolve()
            if cand_p.exists() and cand_p.is_file():
                snippet = extract_symbol_snippet(cand_p, f"{s_line}-{e_line}", max_lines=90)
                if snippet:
                    label = f"L{s_line}-L{e_line}" if e_line > s_line else f"L{s_line}"
                    auto_blocks.append(f"#### `{rel_f}` — `{label}`\n```python\n{snippet}\n```")
                    break
    return auto_blocks


def _normalize_file_list(raw: Any) -> list[str]:
    """Normalize target_files / prohibited_files into a deduplicated list of path strings."""
    if not raw:
        return []
    items = [raw] if isinstance(raw, (str, dict)) else (list(raw) if isinstance(raw, (list, tuple, set)) else [])
    out: list[str] = []
    for item in items:
        val = ""
        if isinstance(item, str):
            val = item.strip()
        elif isinstance(item, dict):
            val = str(item.get("file") or item.get("path") or item.get("target_file") or item.get("name") or "").strip()
        while val.startswith("./"):
            val = val[2:]
        if val == ".":
            val = ""
        if val and val not in out:
            out.append(val)
    return out


def _normalize_target_symbols(raw: Any) -> list[str]:
    """Normalize target_symbols (strings, {'file': ..., 'symbol': ...} dicts, or file->symbol maps) into ['file:symbol', ...] strings."""
    if not raw:
        return []

    out: list[str] = []

    def _add(val: str) -> None:
        v = val.strip()
        if v and v not in out:
            out.append(v)

    if isinstance(raw, str):
        _add(raw)
        return out

    if isinstance(raw, dict):
        known_descriptor_keys = {
            "file", "path", "target_file", "module",
            "symbol", "name", "function", "class", "method",
            "symbols", "names", "functions",
        }
        if any(k in raw for k in known_descriptor_keys):
            f_val = str(raw.get("file") or raw.get("path") or raw.get("target_file") or raw.get("module") or "").strip()
            multi = raw.get("symbols") or raw.get("names") or raw.get("functions")
            if isinstance(multi, (list, tuple, set)):
                for s in multi:
                    s_str = str(s or "").strip()
                    if s_str:
                        _add(f"{f_val}:{s_str}" if f_val and ":" not in s_str else s_str)
            else:
                s_val = str(
                    raw.get("symbol") or raw.get("name") or raw.get("function") or raw.get("class") or raw.get("method") or ""
                ).strip()
                if s_val:
                    _add(f"{f_val}:{s_val}" if f_val and ":" not in s_val else s_val)
        else:
            # Map of {"file.py": "sym"} or {"file.py": ["sym1", "sym2"]}
            for k, v in raw.items():
                f_key = str(k or "").strip()
                if isinstance(v, (list, tuple, set)):
                    for s in v:
                        s_str = str(s or "").strip()
                        if s_str:
                            _add(f"{f_key}:{s_str}" if f_key and ":" not in s_str else s_str)
                elif isinstance(v, str) and v.strip():
                    s_str = v.strip()
                    _add(f"{f_key}:{s_str}" if f_key and ":" not in s_str else s_str)
        return out

    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            for norm_s in _normalize_target_symbols(item):
                _add(norm_s)
        return out

    _add(str(raw))
    return out


def _normalize_shared_context(raw: Any) -> list[str]:
    """Normalize shared_context or context_fact_sheet (strings, lists of dicts, or dicts) into a list of strings."""
    if not raw:
        return []

    out: list[str] = []

    def _add(val: str) -> None:
        v = val.strip()
        if v and v not in out:
            out.append(v)

    if isinstance(raw, str):
        _add(raw)
        return out

    if isinstance(raw, dict):
        descriptor_keys = {"file", "path", "symbol", "title", "note", "description", "content", "snippet", "summary", "rule"}
        if any(k in raw for k in descriptor_keys):
            head = str(raw.get("file") or raw.get("path") or raw.get("title") or raw.get("symbol") or "").strip()
            body = str(
                raw.get("note")
                or raw.get("description")
                or raw.get("content")
                or raw.get("snippet")
                or raw.get("summary")
                or raw.get("rule")
                or ""
            ).strip()
            if head and body:
                _add(f"{head}: {body}")
            elif body:
                _add(body)
            elif head:
                _add(head)
            else:
                _add(json.dumps(raw, sort_keys=True))
        else:
            for k, v in raw.items():
                k_str = str(k or "").strip()
                v_str = str(v or "").strip() if not isinstance(v, (dict, list)) else json.dumps(v)
                if k_str and v_str:
                    _add(f"{k_str}: {v_str}")
                elif v_str:
                    _add(v_str)
        return out

    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            for norm_c in _normalize_shared_context(item):
                _add(norm_c)
        return out

    _add(str(raw))
    return out


def _normalize_repo_target_file(repo_dir: Path | str, tf: Any) -> str:
    """Normalize a target file path relative to `repo_dir` so relative and absolute notations always collide."""
    raw = str(tf or "").strip().replace("\\", "/")
    if not raw:
        return ""
    repo_norm = os.path.normpath(str(Path(str(repo_dir or "/workspace").strip()).resolve())).replace("\\", "/")
    repo_rel = repo_norm.lstrip("/")
    if raw.startswith("/"):
        cand_norm = os.path.normpath(raw).replace("\\", "/")
        if cand_norm == repo_norm:
            return ""
        if cand_norm.startswith(f"{repo_norm}/"):
            return cand_norm[len(repo_norm) + 1 :]
        return cand_norm.lstrip("/")
    rel = os.path.normpath(raw).replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if rel == ".":
        return ""
    if repo_rel and rel.startswith(f"{repo_rel}/"):
        rel = rel[len(repo_rel) + 1 :]
    return rel


def check_target_file_overlap(
    plan: dict,
    db_path: Path | str = FORGE_DB_PATH,
) -> list[dict]:
    """Detect if any target_files in `plan` overlap with currently active (queued/running) FORGE chunks."""
    default_repo = str(Path(str(plan.get("repo") or "/workspace").strip()).resolve())
    planned_pairs: set[tuple[str, str]] = set()
    for ch in plan.get("chunks", []):
        ch_repo = str(Path(str(ch.get("repo") or default_repo).strip()).resolve())
        for tf in _normalize_file_list(ch.get("target_files", [])):
            norm_tf = _normalize_repo_target_file(ch_repo, tf)
            if norm_tf:
                planned_pairs.add((ch_repo, norm_tf))

    if not planned_pairs:
        return []

    overlaps: list[dict] = []
    with get_db_connection(db_path) as conn:
        active_rows = conn.execute(
            """
            SELECT b.id AS build_id, b.title AS build_title, b.repo AS build_repo,
                   c.id AS chunk_id, c.chunk_index, c.title AS chunk_title,
                   c.repo AS chunk_repo, c.target_files_json, c.status AS chunk_status
            FROM forge_chunks c
            JOIN forge_builds b ON c.build_id = b.id
            WHERE b.status IN ('queued', 'running', 'awaiting_approval')
              AND c.status IN ('pending', 'running', 'verifying', 'awaiting_approval')
            """
        ).fetchall()

    for r in active_rows:
        active_repo = str(Path(str(r["chunk_repo"] or r["build_repo"] or "/workspace").strip()).resolve())
        t_files = json.loads(r["target_files_json"] or "[]")
        for tf in t_files:
            norm_tf = _normalize_repo_target_file(active_repo, tf)
            if norm_tf and (active_repo, norm_tf) in planned_pairs:
                overlaps.append({
                    "repo": active_repo,
                    "file": norm_tf,
                    "build_id": r["build_id"],
                    "build_title": r["build_title"],
                    "chunk_id": r["chunk_id"],
                    "chunk_title": r["chunk_title"],
                })
    return overlaps


MAX_SINGLE_CHUNK_TARGET_FILES = 3
MAX_CHUNK_TARGET_FILES = 5
MAX_CHUNK_INSTRUCTION_CHARS = 4000
MAX_CHUNK_NUMBERED_TASKS = 6


def _count_numbered_workstreams(instructions: str) -> int:
    """Count top-level numbered task items (e.g. '1. ...', '### 1. ...', '1) ...') in chunk instructions."""
    if not instructions:
        return 0
    matches = re.findall(r"(?m)^\s*(?:###?\s*)?(\d+)[\.\)]\s+\S", instructions)
    if not matches:
        return 0
    return len(set(matches))


def _is_new_symbol_in_instructions(sym_name: str, instructions: str) -> bool:
    """Return True if `sym_name` is explicitly mentioned in `instructions` as being created/implemented."""
    if not instructions or not sym_name:
        return False
    raw_sym = sym_name.split("(")[0].strip()
    if not raw_sym:
        return False
    pattern = rf"\b{re.escape(raw_sym)}\b"
    if not re.search(pattern, instructions):
        return False
    action_words = (
        r"(?:create|creating|created|implement|implementing|implemented|"
        r"add|adding|added|define|defining|defined|introduce|introducing|new|write|writing)"
    )
    for m in re.finditer(pattern, instructions):
        start = max(0, m.start() - 120)
        end = min(len(instructions), m.end() + 120)
        window = instructions[start:end].lower()
        if re.search(rf"\b{action_words}\b", window):
            return True
    return False


def _is_new_file_in_instructions(rel_file: str, instructions: str, title: str = "") -> bool:
    """Return True if `rel_file` is explicitly described as being created/added/written in `instructions` or `title`."""
    if not rel_file:
        return False
    raw_file = rel_file.strip()
    while raw_file.startswith("./"):
        raw_file = raw_file[2:]
    if not raw_file:
        return False
    basename = Path(raw_file).name

    targets = [re.escape(raw_file)]
    if basename and basename != raw_file:
        targets.append(re.escape(basename))
    target_pattern = r"(?:" + "|".join(targets) + r")"

    action_words = (
        r"(?:create|creating|created|add|adding|added|new|write|writing|written|"
        r"implement|implementing|implemented|introduce|introducing|introduced|scaffold|scaffolding)"
    )

    # 1. Check title
    if title:
        if re.search(target_pattern, title, re.IGNORECASE) and re.search(rf"\b{action_words}\b", title, re.IGNORECASE):
            return True

    if not instructions:
        return False

    # 2. Check explicit direct creation phrases like "create <file>", "add <file>", "write <file>", "new file <file>"
    direct_creation = (
        rf"\b(?:create|creating|created|add|adding|added|write|writing|written|scaffold|scaffolding|implement|implementing)\s+"
        rf"(?:a\s+|the\s+)?(?:new\s+)?(?:file|module|script|test|test\s+file)?\s*[`'\"]?{target_pattern}\b[`'\"]?"
    )
    if re.search(direct_creation, instructions, re.IGNORECASE):
        return True

    new_file_phrase = rf"\b(?:new\s+file|new\s+module|new\s+script|new\s+test)\s+[`'\"]?{target_pattern}\b[`'\"]?"
    if re.search(new_file_phrase, instructions, re.IGNORECASE):
        return True

    # 3. Check existing-file reference phrases like "In <file>" or "Update <file>"
    existing_verbs = r"(?:update|updating|modify|modifying|edit|editing)"
    existing_pattern = rf"\b{existing_verbs}\s+[`'\"]?{target_pattern}\b[`'\"]?"
    in_file_pattern = rf"(?:^|[\n\.\;\:\-]\s*|\b(?:and|then)\s+)in\s+[`'\"]?{target_pattern}\b[`'\"]?"

    has_existing_ref = bool(
        re.search(existing_pattern, instructions, re.IGNORECASE)
        or re.search(in_file_pattern, instructions, re.IGNORECASE)
    )

    if has_existing_ref:
        return False

    # 4. Check if file is mentioned and windows around it contain creation verbs
    for m in re.finditer(target_pattern, instructions, re.IGNORECASE):
        start = max(0, m.start() - 120)
        end = min(len(instructions), m.end() + 120)
        window = instructions[start:end].lower()
        if re.search(rf"\b{action_words}\b", window):
            return True

    return False


def _matches_existing_file_reference(rel_file: str, instructions: str) -> bool:
    """Return True if instructions explicitly say 'In <file>', 'Update <file>', or 'Modify <file>'."""
    if not rel_file or not instructions:
        return False
    raw_file = rel_file.strip()
    while raw_file.startswith("./"):
        raw_file = raw_file[2:]
    if not raw_file:
        return False
    basename = Path(raw_file).name

    targets = [re.escape(raw_file)]
    if basename and basename != raw_file:
        targets.append(re.escape(basename))
    target_pattern = r"(?:" + "|".join(targets) + r")"

    in_pattern = rf"(?:^|[\n\.\;\:\-]\s*|\b(?:and|then)\s+)in\s+[`'\"]?{target_pattern}\b[`'\"]?"
    update_pattern = rf"\b(?:update|updating|updates\s+to|modify|modifying|edit|editing)\s+[`'\"]?{target_pattern}\b[`'\"]?"

    return bool(
        re.search(in_pattern, instructions, re.IGNORECASE)
        or re.search(update_pattern, instructions, re.IGNORECASE)
    )


def _get_close_files_hint(ch_repo: Path, rel_file: str) -> str:
    """Return a hint suggesting closely matching files if a target or test file is missing."""
    try:
        raw_file = rel_file.strip()
        while raw_file.startswith("./"):
            raw_file = raw_file[2:]
        target_path = (ch_repo / raw_file).resolve() if not Path(raw_file).is_absolute() else Path(raw_file).resolve()
        search_dir = target_path.parent if target_path.parent.exists() else ch_repo
        if not search_dir.exists():
            return ""

        candidates: list[str] = []
        for p in search_dir.iterdir():
            if p.is_file():
                try:
                    rel_p = str(p.relative_to(ch_repo))
                except ValueError:
                    rel_p = p.name
                candidates.append(rel_p)

        matches = difflib.get_close_matches(raw_file, candidates, n=3, cutoff=0.5)
        if not matches:
            base = Path(raw_file).name
            base_candidates = [Path(c).name for c in candidates]
            base_matches = difflib.get_close_matches(base, base_candidates, n=3, cutoff=0.5)
            if base_matches:
                matches = [c for c in candidates if Path(c).name in base_matches]

        if matches:
            if len(matches) == 1:
                return f"Did you mean '{matches[0]}'?"
            return f"Did you mean one of: {', '.join(repr(m) for m in matches)}?"
    except Exception:
        pass
    return ""


def _detect_multi_branch_git_surgery(instructions: str) -> str | None:
    """Detect if chunk instructions instruct the worker to manually push, cherry-pick, or sync multiple git branches."""
    if not instructions:
        return None

    # 1. Phrases explicitly mentioning syncing/pushing multiple/stacked branches
    stacked_phrase = re.search(
        r"(?:push|sync|propagate|cherry-pick|cherry\s+pick|merge)\s+(?:commits?\s+)?(?:(?:across|from|between|into)\s+)?(?:both|multiple|stacked)\s+(?:git\s+)?branches",
        instructions,
        re.IGNORECASE,
    )
    if stacked_phrase:
        return f"instruction directs worker to {stacked_phrase.group(0)}"

    stacked_surgery = re.search(
        r"(?:stacked[- ]branch|multi[- ]branch)\s+(?:git\s+)?(?:surgery|push|sync|cherry-pick|propagation)",
        instructions,
        re.IGNORECASE,
    )
    if stacked_surgery:
        return f"instruction directs '{stacked_surgery.group(0)}'"

    # 2. git push with multiple branch arguments (e.g. 'git push origin feat/a feat/b' or 'git push origin br1 br2')
    git_push_matches = re.finditer(r"\bgit\s+push\b([^\n;&|]*)", instructions, re.IGNORECASE)
    for m in git_push_matches:
        line = m.group(1).strip()
        tokens = [t for t in line.split() if not t.startswith("-")]
        if not tokens:
            continue
        remotes = {"origin", "upstream"}
        if tokens[0].lower() in remotes:
            branch_tokens = tokens[1:]
        else:
            branch_tokens = tokens
        if len(branch_tokens) >= 2:
            return f"instruction contains multi-branch push ('git push ... {' '.join(branch_tokens)}')"

    # 3. Mentioning multiple distinct feat/ or feature/ branches alongside git push/cherry-pick/sync
    feat_branches = set(re.findall(r"\b(?:feat|feature)/[a-zA-Z0-9_\-\./]+", instructions, re.IGNORECASE))
    if len(feat_branches) >= 2:
        if re.search(
            r"\b(?:git\s+push|git\s+cherry-pick|git\s+merge|cherry-pick|sync|propagate)\b",
            instructions,
            re.IGNORECASE,
        ):
            return f"instruction instructs syncing or pushing multiple stacked branches ({', '.join(sorted(feat_branches))})"

    return None


MAX_WHOLE_CLASS_SYMBOL_LINES = 150


def _check_oversized_class_symbol(
    file_path: Path,
    sym_name: str,
    max_class_lines: int = MAX_WHOLE_CLASS_SYMBOL_LINES,
) -> str | None:
    """Return an error string if `sym_name` targets a whole Python class exceeding `max_class_lines` lines."""
    p = Path(file_path)
    if p.suffix != ".py" or not p.exists() or not p.is_file():
        return None
    if "." in sym_name:
        return None
    if _EXPLICIT_LINE_RANGE_RE.match(sym_name) or _PARENTHETICAL_LINE_RANGE_RE.match(sym_name):
        return None
    clean_sym = sym_name.split("(")[0].strip()
    if not clean_sym or _EXPLICIT_LINE_RANGE_RE.match(clean_sym) or _PARENTHETICAL_LINE_RANGE_RE.match(clean_sym):
        return None

    try:
        src = p.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except Exception:
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == clean_sym:
            start_lineno = getattr(node, "lineno", 1) or 1
            end_lineno = getattr(node, "end_lineno", start_lineno) or start_lineno
            span = end_lineno - start_lineno + 1
            if span > max_class_lines:
                return (
                    f"target symbol '{sym_name}' in '{p.name}' is an oversized whole-class target "
                    f"({span} lines > {max_class_lines} max). Whole-class targeting on large classes "
                    f"causes worker timeouts; pin a specific method (e.g. '{clean_sym}.method_name') or "
                    f"an explicit line range (e.g. '{clean_sym}:{start_lineno}-{end_lineno}')."
                )
    return None


def _get_available_symbols_hint(
    target_path: Path,
    sym_name: str,
    rel_file: str,
    max_symbols: int = 25,
) -> str:
    """Return a concise hint listing available top-level symbols or class methods for a missing symbol."""
    p = Path(target_path)
    if p.suffix != ".py" or not p.exists() or not p.is_file():
        return ""

    try:
        content = p.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(content, filename=str(p))
    except Exception:
        tree = None
        content = ""
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

    clean_sym = str(sym_name or "").split("(")[0].split(":")[0].strip()

    # 1. If a class method was requested (e.g. ClassName.method), list methods on the matched class
    if tree is not None and "." in clean_sym:
        parts = [part.strip() for part in clean_sym.split(".") if part.strip()]
        if len(parts) >= 2:
            target_class = None
            class_name = ""
            for cand in reversed(parts[:-1]):
                for node in ast.walk(tree):
                    if isinstance(node, ast.ClassDef) and node.name == cand:
                        target_class = node
                        class_name = cand
                        break
                if target_class is not None:
                    break

            if target_class is not None:
                methods: list[str] = []
                for item in target_class.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name not in methods:
                            methods.append(item.name)
                if methods:
                    displayed = methods[:max_symbols]
                    more = f" (+{len(methods) - max_symbols} more)" if len(methods) > max_symbols else ""
                    return f"Available symbols in '{rel_file}' (methods on '{class_name}'): {', '.join(displayed)}{more}."

    # 2. Top-level function and class symbols
    top_symbols: list[str] = []
    if tree is not None:
        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name not in top_symbols:
                    top_symbols.append(node.name)

    # 3. Fallback regex extraction if AST parsing failed
    if not top_symbols and content:
        for m in re.finditer(r'^(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', content, re.M):
            if m.group(1) not in top_symbols:
                top_symbols.append(m.group(1))
        for m in re.finditer(r'^class\s+([a-zA-Z_][a-zA-Z0-9_]*)\b', content, re.M):
            if m.group(1) not in top_symbols:
                top_symbols.append(m.group(1))

    if not top_symbols:
        return ""

    displayed = top_symbols[:max_symbols]
    more = f" (+{len(top_symbols) - max_symbols} more)" if len(top_symbols) > max_symbols else ""
    return f"Available symbols in '{rel_file}': {', '.join(displayed)}{more}."


def _is_chunk_0_present_in_plan(all_chunks: list) -> bool:
    """Return True if chunk 0 (0-indexing) is explicitly referenced or present in all_chunks."""
    for c in all_chunks:
        if not isinstance(c, dict):
            continue
        for key in ("id", "chunk_id"):
            val = str(c.get(key) or "").strip().lower()
            if val in ("0", "c0", "c-0", "chunk-0", "chunk_0", "chunk0"):
                return True
        raw = c.get("depends_on")
        if raw is not None:
            raw_list = [raw] if isinstance(raw, (int, str)) else list(raw)
            for item in raw_list:
                item_str = str(item).strip().lower()
                if item_str in ("0", "c0", "c-0", "chunk-0", "chunk_0", "chunk0") or item == 0:
                    return True
        title = str(c.get("title") or "").lower()
        if re.search(r"\bchunk[-_\s]*0\b", title) or re.search(r"\bc0\b", title):
            return True
    return False


def _coerce_dependency_ref(
    d: Any,
    chunk_idx: int,
    n_chunks: int,
    chunk_0_present: bool,
    id_to_index: dict[str, int],
) -> Any:
    """Coerce string/integer chunk dependency reference to integer 0-indexed chunk index."""
    if isinstance(d, int):
        if d == 0:
            return 0
        if chunk_idx == 1 and d == 1 and not chunk_0_present:
            return 0
        return d

    d_str = str(d).strip()
    d_lower = d_str.lower()
    if d_lower in id_to_index:
        return id_to_index[d_lower]

    m = re.match(r"^(?:c(?:hunk)?[-_ ]?)?(\d+)$", d_lower)
    if m:
        num = int(m.group(1))
        if num == 0:
            return 0
        if chunk_idx == 1 and num == 1 and not chunk_0_present:
            return 0
        if not chunk_0_present and 1 <= num <= n_chunks and num <= chunk_idx:
            return num - 1
        return num

    return d


def _normalize_chunk_dict_in_place(ch: dict, idx: int, all_chunks: list) -> None:
    """Auto-normalize chunk aliases (files -> target_files, description/prompt -> instructions, depends_on coercion)."""
    if not isinstance(ch, dict):
        return

    # 1. Normalize target_files from target_files or files
    t_files = ch.get("target_files") or ch.get("files")
    if t_files is not None:
        ch["target_files"] = t_files

    # 2. Normalize instructions from instructions, description, or prompt
    instr = ch.get("instructions") or ch.get("description") or ch.get("prompt")
    if instr is not None:
        ch["instructions"] = instr

    # 3. Normalize depends_on string / 1-indexed references to integer 0-indexed indices
    raw_deps = ch.get("depends_on")
    if raw_deps is not None:
        chunk_0_present = _is_chunk_0_present_in_plan(all_chunks)
        id_to_index: dict[str, int] = {}
        for c_idx, c_obj in enumerate(all_chunks):
            if isinstance(c_obj, dict):
                cid = c_obj.get("id")
                if cid is not None:
                    id_to_index[str(cid).strip().lower()] = c_idx
                c_chunk_id = c_obj.get("chunk_id")
                if c_chunk_id is not None:
                    id_to_index[str(c_chunk_id).strip().lower()] = c_idx

        raw_list = [raw_deps] if isinstance(raw_deps, (int, str)) else list(raw_deps)
        norm_list = []
        for d in raw_list:
            norm_list.append(_coerce_dependency_ref(d, idx, len(all_chunks), chunk_0_present, id_to_index))
        ch["depends_on"] = norm_list

    # 4. Normalize target_branch from target_branch or branch
    tb = ch.get("target_branch") or ch.get("branch")
    if tb is not None:
        ch["target_branch"] = str(tb).strip()

    # 5. Normalize legacy 3.x Flash worker_model values to DEFAULT_WORKER_MODEL
    if ch.get("worker_model") is not None:
        ch["worker_model"] = normalize_worker_model(ch.get("worker_model"))


def _resolve_child_git_repo_for_targets(base_repo: Path, target_files: list[str]) -> Optional[Path]:
    """If none of `target_files` exist under `base_repo` (or have existing parent dirs under `base_repo`),
    check immediate child git repositories under `base_repo` (e.g. `/workspace/mirrormere`) and return
    the child repository path if the target files (or their parent directories) exist there.
    """
    if not base_repo.exists() or not base_repo.is_dir():
        return None

    clean_files: list[str] = []
    for f in target_files:
        rel = str(f or "").strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or Path(rel).is_absolute():
            continue
        clean_files.append(rel)

    if not clean_files:
        return None

    # If any target file already exists in base_repo, keep base_repo
    for rel in clean_files:
        if (base_repo / rel).exists():
            return None

    try:
        child_repos = sorted(
            p for p in base_repo.iterdir()
            if p.is_dir() and not p.name.startswith(".") and (p / ".git").exists()
        )
    except Exception:
        return None

    if not child_repos:
        return None

    # 1. Check if a target file starts with "<child_repo_name>/" (e.g. "mirrormere/internal/foo.go")
    for child in child_repos:
        prefix = f"{child.name}/"
        if any(rel.startswith(prefix) and (child / rel[len(prefix):]).exists() for rel in clean_files):
            return child

    # 2. Check if any target file exists directly inside a child git repository
    for child in child_repos:
        if any((child / rel).exists() for rel in clean_files):
            return child

    # 3. If files are new, check if none of their parent dirs exist in base_repo (other than '.')
    #    while at least one parent dir exists in a child git repository
    non_dot_parents = [str(Path(rel).parent) for rel in clean_files if str(Path(rel).parent) not in ("", ".")]
    if non_dot_parents and not any((base_repo / p).exists() for p in non_dot_parents):
        for child in child_repos:
            if any((child / p).exists() for p in non_dot_parents):
                return child

    return None


def _detect_manual_git_commit_or_push_in_cmd(cmd: str) -> Optional[str]:
    """Detect if a verification command contains manual git commit or git push subcommands."""
    if not cmd:
        return None
    m = re.search(
        r"\bgit\s+(?:(?:-C|-c|--git-dir|--work-tree)\s+\S+\s+|-[^\s]+\s+)*(commit|push)\b",
        cmd,
        re.IGNORECASE,
    )
    if m:
        return f"git {m.group(1).lower()}"
    return None


def _normalize_forge_plan_in_place(plan: dict, from_enqueue: bool = False) -> None:
    """Auto-normalize a ForgePlan dict in-place before validation or enqueueing.

    1. Auto-populates `origin_channel_id` from `channel_id` when `origin_channel_id` is missing/empty/0.
    2. Auto-resolves sub-repositories (e.g. `/workspace/mirrormere`) when `repo` defaults to `/workspace`
       and `target_files` exist in a child git repository under `/workspace` rather than `/workspace`.
    3. Auto-synthesizes `context_fact_sheet` from plan `title` and chunk `title`/`description`/`instructions`
       when `context_fact_sheet` and `shared_context` are missing or empty.
    4. Normalizes chunk aliases and, when `from_enqueue=True` (or `auto_split_chunks=True`), auto-caps
       oversized `target_files` lists (>3 files in single-chunk or >max_files) by keeping the top 3 primary
       code files in `target_files` and appending secondary asset/data paths into the chunk instructions notes.
    """
    if not isinstance(plan, dict):
        return

    # 1. Auto-default origin_channel_id from channel_id
    origin_cid = plan.get("origin_channel_id")
    if not origin_cid or str(origin_cid).strip() in ("", "0", "None"):
        cand_cid = plan.get("channel_id")
        if cand_cid and str(cand_cid).strip().isdigit() and int(str(cand_cid).strip()) != 0:
            plan["origin_channel_id"] = cand_cid

    # Normalize chunk dicts first so instructions/target_files are populated from description/files aliases
    chunks = plan.get("chunks")
    if isinstance(chunks, list):
        for idx, ch in enumerate(chunks):
            if isinstance(ch, dict):
                _normalize_chunk_dict_in_place(ch, idx, chunks)

    # 1b. Auto-resolve child git repositories under /workspace when repo defaults to /workspace
    ws_str = str(WORKSPACE_DIR)
    ws_resolved = WORKSPACE_DIR.resolve()
    plan_repo_raw = str(plan.get("repo") or "").strip()
    is_default_plan_repo = not plan_repo_raw or plan_repo_raw == "/workspace" or Path(plan_repo_raw).resolve() == ws_resolved
    if not plan_repo_raw or plan_repo_raw == "/workspace":
        base_search_repo = ws_resolved
    else:
        base_search_repo = Path(plan_repo_raw).resolve()

    if isinstance(chunks, list) and chunks:
        resolved_chunk_repos: list[str] = []
        for ch in chunks:
            if not isinstance(ch, dict):
                continue
            ch_repo_raw = str(ch.get("repo") or "").strip()
            ch_is_default = (
                not ch_repo_raw
                or ch_repo_raw == "/workspace"
                or Path(ch_repo_raw).resolve() == ws_resolved
                or (is_default_plan_repo and ch_repo_raw == plan_repo_raw)
            )
            if ch_is_default and is_default_plan_repo:
                t_files = _normalize_file_list(ch.get("target_files"))
                sub_repo = _resolve_child_git_repo_for_targets(base_search_repo, t_files)
                if sub_repo is not None:
                    sub_repo_str = str(sub_repo)
                    ch["repo"] = sub_repo_str
                    # Strip leading "<child_repo_name>/" prefix from target_files if present
                    prefix = f"{sub_repo.name}/"
                    if isinstance(ch.get("target_files"), list):
                        new_t_files = []
                        for tf in ch["target_files"]:
                            tf_s = str(tf).strip()
                            while tf_s.startswith("./"):
                                tf_s = tf_s[2:]
                            if tf_s.startswith(prefix) and (sub_repo / tf_s[len(prefix):]).exists():
                                new_t_files.append(tf_s[len(prefix):])
                            else:
                                new_t_files.append(tf)
                        ch["target_files"] = new_t_files
                    resolved_chunk_repos.append(sub_repo_str)
                else:
                    resolved_chunk_repos.append(ch_repo_raw or plan_repo_raw or ws_str)
            else:
                resolved_chunk_repos.append(ch_repo_raw or plan_repo_raw or ws_str)

        if is_default_plan_repo and resolved_chunk_repos:
            unique_repos = set(resolved_chunk_repos)
            if len(unique_repos) == 1:
                only_repo = next(iter(unique_repos))
                if only_repo and only_repo != (plan_repo_raw or ws_str):
                    plan["repo"] = only_repo

    # 2. Auto-synthesize context_fact_sheet when missing/empty (unless context_fact_sheet was explicitly passed as [] with 0 chunks)
    existing_facts = _normalize_shared_context(
        plan.get("context_fact_sheet")
        or plan.get("shared_context")
        or plan.get("facts")
        or plan.get("invariants")
        or ([plan["objective"]] if plan.get("objective") else [])
    )
    if not existing_facts:
        has_explicit_empty = "context_fact_sheet" in plan and plan.get("context_fact_sheet") == [] and not chunks
        if not has_explicit_empty:
            synth_facts: list[str] = []
            p_title = str(plan.get("title") or "").strip()
            if p_title:
                synth_facts.append(f"Build Objective: {p_title}")
            if isinstance(chunks, list):
                for ch in chunks:
                    if not isinstance(ch, dict):
                        continue
                    c_title = str(ch.get("title") or "").strip()
                    c_desc = str(ch.get("description") or ch.get("instructions") or ch.get("prompt") or "").strip()
                    if c_title and f"Chunk: {c_title}" not in synth_facts and c_title != p_title:
                        synth_facts.append(f"Chunk: {c_title}")
                    if c_desc:
                        for raw_line in c_desc.splitlines():
                            clean_line = re.sub(r"^[\s\-\*\d\.\)\#]+", "", raw_line).strip()
                            if len(clean_line) >= 15 and clean_line not in synth_facts:
                                synth_facts.append(clean_line[:240])
                                if len(synth_facts) >= 3:
                                    break
                    if len(synth_facts) >= 3:
                        break
            if synth_facts:
                plan["context_fact_sheet"] = synth_facts[:3]

    # 3. Auto-cap oversized target_files during enqueue (or when auto_split_chunks / channel_id shorthand is used)
    allow_large = bool(plan.get("allow_large_chunk", False))
    should_cap_files = from_enqueue or bool(plan.get("auto_split_chunks")) or ("channel_id" in plan and "origin_channel_id" not in plan)
    if should_cap_files and not allow_large and isinstance(chunks, list) and chunks:
        is_single = len(chunks) == 1
        max_f = MAX_SINGLE_CHUNK_TARGET_FILES if is_single else MAX_CHUNK_TARGET_FILES
        for ch in chunks:
            if not isinstance(ch, dict) or ch.get("allow_large_chunk"):
                continue
            t_files = _normalize_file_list(ch.get("target_files"))
            if len(t_files) > max_f:
                code_exts = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".c", ".cpp", ".h", ".R", ".sh")
                primary = [
                    f for f in t_files
                    if f.endswith(code_exts) and not Path(f).name.startswith("test_") and not Path(f).name.endswith("_test.py")
                ]
                tests = [
                    f for f in t_files
                    if f not in primary and (Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py") or f.endswith(code_exts))
                ]
                others = [f for f in t_files if f not in primary and f not in tests]
                ordered = primary + tests + others
                kept = ordered[:max_f]
                overflow = ordered[max_f:]
                ch["target_files"] = kept
                note = f"\n\nAdditional secondary/companion paths in scope: {', '.join(overflow)}"
                cur_instr = str(ch.get("instructions") or "").strip()
                if overflow and note.strip() not in cur_instr and (len(cur_instr) + len(note) <= MAX_CHUNK_INSTRUCTION_CHARS):
                    ch["instructions"] = f"{cur_instr}{note}".strip()
                if "description" in ch and isinstance(ch["description"], str):
                    ch["description"] = ch["instructions"]


def _is_single_segment_unscoped_test(seg: str) -> bool:
    seg_clean = seg.strip()
    m_go = re.match(r"^go\s+test(?:\s+(.*))?$", seg_clean)
    if m_go:
        go_args = (m_go.group(1) or "").strip()
        go_tokens = [t for t in go_args.split() if not t.startswith("-")]
        if not go_tokens or "./..." in go_tokens or "..." in go_tokens:
            return True
        return False

    m = re.match(r"^(?:pytest|python[0-9.]*\s+-m\s+pytest)(?:\s+(.*))?$", seg_clean)
    if not m:
        return False
    args = m.group(1) or ""
    tokens = args.split()
    if not tokens:
        return True
    if any(t.endswith(".py") or ".py::" in t or t.startswith("-k") or t.startswith("-m") for t in tokens):
        return False
    if "-k" in tokens or "-m" in tokens:
        return False
    generic_targets = {"tests", "tests/", "tools", "tools/", ".", "./"}
    return all(t.startswith("-") or t in generic_targets for t in tokens)


def is_unscoped_pytest(cmd: str) -> bool:
    """Detect unconstrained full repository test suite runs (e.g. bare pytest or pytest tests/)."""
    cmd_clean = cmd.strip()
    if not cmd_clean:
        return False
    unquoted = re.sub(r"(['\"])(?:\\.|(?!\1).)*\1", "'quoted'", cmd_clean)
    if "&&" not in unquoted and ";" not in unquoted and "||" not in unquoted and "\n" not in unquoted:
        return _is_single_segment_unscoped_test(cmd_clean)
    for seg in re.split(r"(?:&&|\|\||;|\n)", cmd_clean):
        if _is_single_segment_unscoped_test(seg):
            return True
    return False


_SLOW_VERIFICATION_SCRIPT_PATTERNS = (
    "test_*feedback_study*.py",
    "*feedback_study*.py",
    "benchmark_*.py",
    "*_benchmark.py",
    "backtest_*.py",
    "*_backtest.py",
    "walk_forward_*.py",
    "*_walk_forward*.py",
    "run_unified_benchmark_gate.py",
)


def _matches_slow_verification_basename(path_or_name: str) -> Optional[str]:
    """Return the matched slow-verification basename if `path_or_name` matches a slow pattern."""
    clean = str(path_or_name or "").strip().split("::", 1)[0]
    if not clean:
        return None
    base = Path(clean.replace("\\", "/")).name.lower()
    if not base:
        return None
    for pat in _SLOW_VERIFICATION_SCRIPT_PATTERNS:
        if fnmatch.fnmatch(base, pat):
            return Path(clean.replace("\\", "/")).name
    return None


def _is_truthy_env_flag(val: str) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes")


def is_slow_benchmark_or_backtest_verification_cmd(
    cmd: str,
    allow_slow_verification: bool = False,
) -> tuple[bool, str]:
    """Detect slow multi-year walk-forward, feedback-study, benchmark, or backtest scripts in verification_cmd."""
    cmd_clean = (cmd or "").strip()
    if not cmd_clean:
        return False, ""
    if allow_slow_verification or _is_truthy_env_flag(os.environ.get("FORGE_ALLOW_SLOW_VERIFICATION", "")):
        return False, ""

    try:
        lexer = shlex.shlex(cmd_clean, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except Exception:
        tokens = cmd_clean.split()

    separators = {";", "&&", "||", "&", "|", "\n", "(", ")"}
    non_exec_cmds = {
        "ruff", "flake8", "black", "isort", "mypy", "pyright",
        "git", "echo", "printf", "ls", "cat", "head", "tail",
        "wc", "stat", "cd", "true", "false", "mkdir", "cp", "mv", "rm",
    }
    non_exec_py_modules = {
        "py_compile", "compileall", "ruff", "flake8", "black",
        "isort", "mypy", "pip", "venv", "http.server",
    }
    pytest_value_opts = {
        "-k", "-m", "-o", "-c", "--rootdir", "--confcutdir", "--basetemp",
        "--junitxml", "--maxfail", "-W", "-n", "--dist", "--tb", "--capture",
        "-l", "--log-level", "--reruns",
    }
    modal_script_names = {"modal_harness.py", "modal_verify.py"}
    modal_module_names = {"modal_harness", "modal_verify", "tools.modal_harness", "tools.modal_verify"}

    exported_allow = False
    idx = 0
    n = len(tokens)
    while idx < n:
        if tokens[idx] in separators:
            idx += 1
            continue
        seg: list[str] = []
        while idx < n and tokens[idx] not in separators:
            seg.append(tokens[idx])
            idx += 1
        if not seg:
            continue

        pos = 0
        seg_allow = False
        if seg[0] == "export":
            for t in seg[1:]:
                if "=" in t:
                    k, v = t.split("=", 1)
                    if k == "FORGE_ALLOW_SLOW_VERIFICATION" and _is_truthy_env_flag(v):
                        exported_allow = True
            continue

        while pos < len(seg):
            t = seg[pos]
            t_name = Path(t).name.lower()
            if t_name in ("env", "nohup", "time"):
                pos += 1
                continue
            if t_name == "nice":
                pos += 1
                if pos < len(seg) and seg[pos] in ("-n", "--adjustment") and pos + 1 < len(seg):
                    pos += 2
                elif pos < len(seg) and seg[pos].startswith("-n") and len(seg[pos]) > 2:
                    pos += 1
                continue
            if t_name == "timeout":
                pos += 1
                while pos < len(seg) and seg[pos].startswith("-"):
                    if seg[pos] in ("-s", "--signal", "-k", "--kill-after") and pos + 1 < len(seg):
                        pos += 2
                    else:
                        pos += 1
                if pos < len(seg):
                    pos += 1  # duration
                continue
            if t_name in ("uv", "poetry", "pipenv") and pos + 1 < len(seg) and seg[pos + 1] == "run":
                pos += 2
                continue
            if "=" in t and not t.startswith("-") and not t.startswith("/"):
                k, v = t.split("=", 1)
                if k == "FORGE_ALLOW_SLOW_VERIFICATION" and _is_truthy_env_flag(v):
                    seg_allow = True
                pos += 1
                continue
            break

        if pos >= len(seg) or exported_allow or seg_allow:
            continue

        cmd_tok = seg[pos]
        cmd_base = Path(cmd_tok).name.lower()
        if cmd_base in non_exec_cmds or cmd_base in modal_script_names:
            continue

        # Direct script invocation (e.g. ./benchmark_walk_forward.py)
        direct_match = _matches_slow_verification_basename(cmd_tok)
        if direct_match:
            return True, f"slow script '{direct_match}'"

        is_py = cmd_base in ("python", "python3") or cmd_base.startswith("python3.")
        is_sh = cmd_base in ("sh", "bash")
        is_pytest = cmd_base in ("pytest", "py.test")

        if is_py:
            args = seg[pos + 1 :]
            arg_idx = 0
            skip_next = False
            py_mode = "script"  # or "pytest", "ignore", "modal"
            pytest_args_start = 0
            while arg_idx < len(args):
                arg = args[arg_idx]
                if skip_next:
                    skip_next = False
                    arg_idx += 1
                    continue
                if arg in ("-W", "-X", "--check-hash-based-pycs"):
                    skip_next = True
                    arg_idx += 1
                    continue
                if arg in ("-c", "--command") or (arg.startswith("-c") and not arg.startswith("--")):
                    py_mode = "ignore"
                    break
                if arg == "-m":
                    if arg_idx + 1 < len(args):
                        mod = args[arg_idx + 1].strip().lower()
                        if mod in modal_module_names:
                            py_mode = "modal"
                        elif mod in ("pytest", "py.test"):
                            py_mode = "pytest"
                            pytest_args_start = arg_idx + 2
                        elif mod in non_exec_py_modules:
                            py_mode = "ignore"
                        else:
                            mod_last = mod.split(".")[-1] + ".py"
                            mod_match = _matches_slow_verification_basename(mod_last)
                            if mod_match:
                                return True, f"slow module '{args[arg_idx + 1]}'"
                            py_mode = "ignore"
                    break
                if arg.startswith("-m") and len(arg) > 2:
                    mod = arg[2:].strip().lower()
                    if mod in modal_module_names:
                        py_mode = "modal"
                    elif mod in ("pytest", "py.test"):
                        py_mode = "pytest"
                        pytest_args_start = arg_idx + 1
                    elif mod in non_exec_py_modules:
                        py_mode = "ignore"
                    else:
                        mod_last = mod.split(".")[-1] + ".py"
                        mod_match = _matches_slow_verification_basename(mod_last)
                        if mod_match:
                            return True, f"slow module '{arg[2:]}'"
                        py_mode = "ignore"
                    break
                if arg.startswith("-"):
                    arg_idx += 1
                    continue
                # First positional script argument
                if Path(arg.replace("\\", "/")).name.lower() in modal_script_names:
                    py_mode = "modal"
                else:
                    matched = _matches_slow_verification_basename(arg)
                    if matched:
                        return True, f"slow script '{matched}'"
                break

            if py_mode in ("ignore", "modal"):
                continue
            if py_mode == "pytest":
                is_pytest = True
                pytest_args = args[pytest_args_start:]
            else:
                pytest_args = []
        elif is_pytest:
            pytest_args = seg[pos + 1 :]
        elif is_sh:
            args = seg[pos + 1 :]
            arg_idx = 0
            skip_next = False
            while arg_idx < len(args):
                arg = args[arg_idx]
                if skip_next:
                    skip_next = False
                    arg_idx += 1
                    continue
                if arg in ("-o", "+o"):
                    skip_next = True
                    arg_idx += 1
                    continue
                if arg == "-c" and arg_idx + 1 < len(args):
                    inner_slow, inner_reason = is_slow_benchmark_or_backtest_verification_cmd(
                        args[arg_idx + 1],
                        allow_slow_verification=False,
                    )
                    if inner_slow:
                        return True, inner_reason
                    break
                if arg.startswith("-") or arg == "+o":
                    arg_idx += 1
                    continue
                matched = _matches_slow_verification_basename(arg)
                if matched:
                    return True, f"slow script '{matched}'"
                break
            continue
        else:
            pytest_args = []

        if is_pytest:
            skip_next = False
            for arg in pytest_args:
                if skip_next:
                    skip_next = False
                    continue
                if arg in pytest_value_opts:
                    skip_next = True
                    continue
                if arg.startswith("-"):
                    continue
                if Path(arg.split("::", 1)[0].replace("\\", "/")).name.lower() in modal_script_names:
                    continue
                matched = _matches_slow_verification_basename(arg)
                if matched:
                    return True, f"slow pytest target '{matched}'"

    return False, ""


def run_goldfish_plan_preflight(plan: dict) -> tuple[bool, list[str]]:
    """Validate a ForgePlan with zero chat context against existing repository symbols and chunk dependencies."""
    if not isinstance(plan, dict):
        return False, ["Plan must be a JSON object."]

    chunks = plan.get("chunks")
    if not isinstance(chunks, list):
        return False, ["Plan must include a 'chunks' list."]

    findings: list[str] = []
    _normalize_forge_plan_in_place(plan, from_enqueue=False)
    default_repo_str = str(plan.get("repo") or "/workspace").strip()
    n_chunks = len(chunks)

    for idx, ch in enumerate(chunks):
        if isinstance(ch, dict):
            _normalize_chunk_dict_in_place(ch, idx, chunks)

    # 0. Multi-branch git surgery guard & Target/Verification file pre-flight
    accumulated_target_files: set[str] = set()
    accumulated_target_basenames: set[str] = set()

    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            continue
        ch_repo_str = str(ch.get("repo") or default_repo_str).strip()
        ch_repo = Path(ch_repo_str).resolve()
        instructions = str(ch.get("instructions") or "")
        title = str(ch.get("title") or "")
        target_files = ch.get("target_files") or []

        # A. Guard against manual multi-branch git surgery in instructions
        surgery_reason = _detect_multi_branch_git_surgery(instructions)
        if surgery_reason:
            findings.append(
                f"Chunk {idx} instructions instruct manual multi-branch git surgery or stacked-branch propagation "
                f"({surgery_reason}). Keep stacked branch propagation out of worker prompts; the FORGE "
                f"supervisor automatically manages worktree commits and branch synchronization."
            )

        # Current chunk normalized target files
        curr_target_files: set[str] = set()
        curr_target_basenames: set[str] = set()
        if isinstance(target_files, list):
            for f in target_files:
                f_str = str(f).strip()
                while f_str.startswith("./"):
                    f_str = f_str[2:]
                if f_str:
                    curr_target_files.add(f_str)
                    curr_target_basenames.add(Path(f_str).name)

        # B. Target files validation
        if ch_repo.exists() and isinstance(target_files, list):
            for f in target_files:
                rel_f = str(f).strip()
                while rel_f.startswith("./"):
                    rel_f = rel_f[2:]
                if not rel_f:
                    continue
                target_p = (ch_repo / rel_f).resolve() if not Path(rel_f).is_absolute() else Path(rel_f).resolve()

                # (a) Exists on disk
                if target_p.exists() and target_p.is_file():
                    continue
                # (b) Listed in earlier chunks
                if rel_f in accumulated_target_files or Path(rel_f).name in accumulated_target_basenames:
                    continue
                # (c) Marked as new file
                if _is_new_file_in_instructions(rel_f, instructions, title):
                    continue

                # Missing file: flag if parent directory does not exist in ch_repo OR instructions refer to it as existing
                if not target_p.parent.exists() or _matches_existing_file_reference(rel_f, instructions):
                    hint = _get_close_files_hint(ch_repo, rel_f)
                    hint_suffix = f" {hint}" if hint else ""
                    findings.append(
                        f"Chunk {idx} target file '{rel_f}' does not exist in repository and is not marked as a new file in instructions.{hint_suffix}"
                    )

        # C. Verification command test file & manual git commit/push validation
        verification_cmd = str(ch.get("verification_cmd") or "")
        manual_git_sub = _detect_manual_git_commit_or_push_in_cmd(verification_cmd)
        if manual_git_sub:
            findings.append(
                f"Chunk {idx} verification command contains manual git commit/push subcommand ('{manual_git_sub}' in '{verification_cmd}'). "
                "Do not run git commit or git push inside verification_cmd; the FORGE supervisor commits and merges verified worktrees automatically."
            )
        if verification_cmd and is_unscoped_pytest(verification_cmd):
            findings.append(
                f"Chunk {idx} verification command contains unscoped full-suite pytest ('{verification_cmd}'). "
                "Scope test execution strictly to the relevant test file or function under test (e.g. 'pytest tests/test_feature.py')."
            )
        if verification_cmd:
            allow_slow = bool(ch.get("allow_slow_verification") or plan.get("allow_slow_verification"))
            is_slow_cmd, slow_reason = is_slow_benchmark_or_backtest_verification_cmd(
                verification_cmd,
                allow_slow_verification=allow_slow,
            )
            if is_slow_cmd:
                findings.append(
                    f"Chunk {idx} verification command invokes slow benchmark/backtest/feedback-study script "
                    f"({slow_reason} in '{verification_cmd}'). Use fast scoped unit tests for chunk verification "
                    "and route multi-year sweeps to Modal (`modal_harness.py`) or detached jobs."
                )
        if ch_repo.exists() and verification_cmd:
            test_matches = re.findall(
                r"(?:(?:\./)?(?:tests|tools)/(?:[\w\-]+/)*test_[\w\-]+\.py)",
                verification_cmd,
            )
            for t_raw in test_matches:
                t_str = t_raw.strip()
                while t_str.startswith("./"):
                    t_str = t_str[2:]
                t_p = (ch_repo / t_str).resolve() if not Path(t_str).is_absolute() else Path(t_str).resolve()

                # (a) Exists on disk
                if t_p.exists() and t_p.is_file():
                    continue
                # (b) Listed in target_files across chunks[0..idx]
                if (
                    t_str in accumulated_target_files
                    or t_str in curr_target_files
                    or Path(t_str).name in accumulated_target_basenames
                    or Path(t_str).name in curr_target_basenames
                ):
                    continue
                # (c) Marked as new file in instructions/title
                if _is_new_file_in_instructions(t_str, instructions, title):
                    continue

                hint = _get_close_files_hint(ch_repo, t_str)
                hint_suffix = f" {hint}" if hint else ""
                findings.append(
                    f"Chunk {idx} verification command references test file '{t_str}' which does not exist on disk and is not listed in target_files.{hint_suffix}"
                )

        # Update accumulated target files after chunk validation
        accumulated_target_files.update(curr_target_files)
        accumulated_target_basenames.update(curr_target_basenames)

    # 1. Target symbols validation
    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            continue
        ch_repo_str = str(ch.get("repo") or default_repo_str).strip()
        ch_repo = Path(ch_repo_str).resolve()
        instructions = str(ch.get("instructions") or "")
        raw_symbols = ch.get("target_symbols")
        if not raw_symbols:
            continue

        norm_symbols = _normalize_target_symbols(raw_symbols)
        expanded_symbols: list[str] = []
        for s in norm_symbols:
            if "," in s:
                for part in s.split(","):
                    p_clean = part.strip()
                    if p_clean and p_clean not in expanded_symbols:
                        expanded_symbols.append(p_clean)
            else:
                if s not in expanded_symbols:
                    expanded_symbols.append(s)

        for sym_str in expanded_symbols:
            if ":" not in sym_str or sym_str.startswith(":"):
                continue
            rel_file, sym_name = sym_str.split(":", 1)
            rel_file = rel_file.strip()
            sym_name = sym_name.strip()
            while rel_file.startswith("./"):
                rel_file = rel_file[2:]

            target_path = (ch_repo / rel_file).resolve() if not Path(rel_file).is_absolute() else Path(rel_file).resolve()
            if not target_path.exists() or not target_path.is_file():
                continue

            clean_sym = sym_name.split("(")[0].strip()
            snippet = extract_symbol_snippet(target_path, sym_name) or (
                extract_symbol_snippet(target_path, clean_sym) if clean_sym != sym_name else ""
            )

            if not snippet:
                if not _is_new_symbol_in_instructions(sym_name, instructions):
                    hint = _get_available_symbols_hint(target_path, sym_name, rel_file)
                    hint_suffix = f" {hint}" if hint else ""
                    findings.append(
                        f"Chunk {idx} target symbol '{sym_str}' not found in '{rel_file}' and not marked as a new symbol in instructions.{hint_suffix}"
                    )
            else:
                oversized_err = _check_oversized_class_symbol(target_path, sym_name)
                if oversized_err:
                    findings.append(f"Chunk {idx} {oversized_err}")

    # 2. Dependency validation (out-of-range, non-integer, self/circular dependencies)
    dep_graph: dict[int, list[int]] = {i: [] for i in range(n_chunks)}
    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            continue
        raw_deps = ch.get("depends_on")
        if raw_deps is None or raw_deps == []:
            continue

        if isinstance(raw_deps, (int, str)):
            dep_list = [raw_deps]
        elif isinstance(raw_deps, (list, tuple, set)):
            dep_list = list(raw_deps)
        else:
            findings.append(f"Chunk {idx} 'depends_on' must be a list of integer chunk indices, got {type(raw_deps).__name__}.")
            continue

        for d in dep_list:
            try:
                d_int = int(d)
            except (ValueError, TypeError):
                findings.append(f"Chunk {idx} has invalid non-integer depends_on value: {d!r}")
                continue

            if d_int < 0 or d_int >= n_chunks:
                findings.append(
                    f"Chunk {idx} depends_on index {d_int} is out of range (valid range: 0..{n_chunks - 1})."
                )
                continue

            if d_int == idx:
                findings.append(f"Chunk {idx} depends on itself (circular dependency).")
                continue

            if d_int not in dep_graph[idx]:
                dep_graph[idx].append(d_int)

    # Detect cycles in dep_graph using DFS
    color = [0] * n_chunks  # 0=unvisited, 1=visiting, 2=visited
    cycle_path: list[int] = []

    def _dfs_cycle(u: int, path: list[int]) -> bool:
        color[u] = 1
        path.append(u)
        for v in dep_graph[u]:
            if color[v] == 1:
                start_i = path.index(v)
                cycle_path.extend(path[start_i:] + [v])
                return True
            elif color[v] == 0:
                if _dfs_cycle(v, path):
                    return True
        path.pop()
        color[u] = 2
        return False

    for i in range(n_chunks):
        if color[i] == 0:
            if _dfs_cycle(i, []):
                cycle_str = " -> ".join(f"Chunk {c}" for c in cycle_path)
                findings.append(f"Circular chunk dependency detected: {cycle_str}")
                break

    return len(findings) == 0, findings


def _detect_heavy_local_verify_cmd(verification_cmd: str) -> Optional[str]:
    """Return a reason string if `verification_cmd` invokes an unscoped whole-repo JS/web or verify.sh sweep locally."""
    cmd = str(verification_cmd or "").strip()
    if not cmd:
        return None
    low_cmd = cmd.lower()
    if "modal_verify.py" in low_cmd or "modal_ui_webgl.py" in low_cmd:
        return None

    segments = [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\n)", cmd) if seg.strip()]
    for seg in segments:
        # 1. Unscoped `npm run lint` (unless explicitly scoped with `-- <path>`)
        if re.search(r"(?i)\bnpm\s+run\s+lint\b(?!\s+--\s+\S)", seg):
            return "'npm run lint' runs an unscoped whole-repo lint sweep"

        # 2. Unscoped `eslint .` or `eslint ./`
        if re.search(r"(?i)\beslint\b[^;&|\n]*\s+\.(?:/|\s|$)", seg):
            return "'eslint .' runs an unscoped whole-repo lint sweep"

        # 3. Bare `npm test` / `npm run test` without `-- <target>` or explicit file path
        m_test = re.search(r"(?i)\bnpm\s+(?:run\s+)?test\b(.*)$", seg)
        if m_test:
            tail = (m_test.group(1) or "").strip()
            has_scoped_target = False
            if tail:
                if re.search(r"(?:^|\s)--\s+\S", tail):
                    has_scoped_target = True
                else:
                    for tok in tail.split():
                        if tok.startswith("-"):
                            continue
                        if "/" in tok or "." in tok:
                            has_scoped_target = True
                            break
            if not has_scoped_target:
                return "bare 'npm test' runs an unscoped full-repo test suite"

        # 4. Raw `scripts/verify.sh` without `--staged`
        if re.search(r"(?i)(?:^|[\s/\"'])scripts/verify\.sh\b", seg) and "--staged" not in seg:
            return "'scripts/verify.sh' without '--staged' runs a full-repo verification sweep"

    return None


def validate_forge_plan(plan: dict) -> tuple[bool, str]:
    """Deterministically validate a ForgePlan JSON dictionary before enqueueing."""
    if not isinstance(plan, dict):
        return False, "Plan must be a JSON object."

    _normalize_forge_plan_in_place(plan, from_enqueue=False)

    title = str(plan.get("title") or "").strip()
    if not title:
        return False, "Plan is missing required non-empty 'title'."

    origin_cid = plan.get("origin_channel_id")
    if not origin_cid or not str(origin_cid).isdigit():
        return False, "Plan is missing valid numeric 'origin_channel_id'."

    repo_str = str(plan.get("repo") or "/workspace").strip()
    repo_path = Path(repo_str).resolve()
    if not (repo_path / ".git").exists():
        return False, f"Target repo '{repo_str}' is not a valid git repository."

    fact_sheet = _normalize_shared_context(
        plan.get("context_fact_sheet")
        or plan.get("shared_context")
        or plan.get("facts")
        or plan.get("invariants")
        or ([plan["objective"]] if plan.get("objective") else [])
    )
    if not fact_sheet:
        return False, "Plan must include a non-empty 'context_fact_sheet' (or 'shared_context') list of architectural invariants."

    if "propagate_branches" in plan and plan["propagate_branches"] is not None:
        pb = plan["propagate_branches"]
        if not isinstance(pb, list) or not all(isinstance(b, str) and b.strip() for b in pb):
            return False, "Plan 'propagate_branches' must be a list of branch name strings."

    if "target_branch" in plan and plan["target_branch"] is not None and not isinstance(plan["target_branch"], str):
        return False, "Plan 'target_branch' must be a string."

    chunks = plan.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        return False, "Plan must include a non-empty 'chunks' list."

    allow_large_chunk = bool(plan.get("allow_large_chunk", False))
    is_single_chunk = len(chunks) == 1

    for idx, ch in enumerate(chunks):
        if not isinstance(ch, dict):
            return False, f"Chunk at index {idx} must be an object."
        _normalize_chunk_dict_in_place(ch, idx, chunks)
        ch_title = str(ch.get("title") or "").strip()
        if not ch_title:
            return False, f"Chunk {idx} is missing 'title'."
        ch_tb = ch.get("target_branch")
        if ch_tb is not None and not isinstance(ch_tb, str):
            return False, f"Chunk {idx} 'target_branch' must be a string."
        ch_repo_str = str(ch.get("repo") or repo_str).strip()
        ch_repo_path = Path(ch_repo_str).resolve()
        if not (ch_repo_path / ".git").exists():
            return False, f"Chunk {idx} ('{ch_title}') repo '{ch_repo_str}' is not a valid git repository."
        t_files = _normalize_file_list(ch.get("target_files"))
        if not t_files:
            return False, f"Chunk {idx} ('{ch_title}') must specify a non-empty 'target_files' list."
        instr = str(ch.get("instructions") or "").strip()
        if len(instr) < 15:
            return False, f"Chunk {idx} ('{ch_title}') must include detailed TDD 'instructions'."

        if not allow_large_chunk and not ch.get("allow_large_chunk"):
            max_files = MAX_SINGLE_CHUNK_TARGET_FILES if is_single_chunk else MAX_CHUNK_TARGET_FILES
            if len(t_files) > max_files:
                return (
                    False,
                    f"Chunk-Split Gate: Chunk {idx} ('{ch_title}') bundles {len(t_files)} target_files "
                    f"(max {max_files} per chunk). Decompose the ForgePlan into smaller sequential chunks "
                    "(e.g. c0: schema/data + unit tests -> c1: core logic + tests -> c2: docs/publish).",
                )
            if len(instr) > MAX_CHUNK_INSTRUCTION_CHARS:
                return (
                    False,
                    f"Chunk-Split Gate: Chunk {idx} ('{ch_title}') instructions are {len(instr)} chars "
                    f"(max {MAX_CHUNK_INSTRUCTION_CHARS} chars per chunk). Split multi-step workstreams into "
                    "separate sequential chunks so no single chunk hits the 1200s worker timeout.",
                )
            num_tasks = _count_numbered_workstreams(instr)
            if num_tasks > MAX_CHUNK_NUMBERED_TASKS:
                return (
                    False,
                    f"Chunk-Split Gate: Chunk {idx} ('{ch_title}') packs {num_tasks} numbered tasks/workstreams "
                    f"into a single chunk (max {MAX_CHUNK_NUMBERED_TASKS}). Split independent or sequential "
                    "tasks into separate chunks (c0, c1, c2...).",
                )
        # Plan-time heavy-verify guard: block unscoped whole-repo JS/web sweeps and raw scripts/verify.sh
        allow_heavy_verify = bool(plan.get("allow_heavy_verify", False)) or bool(ch.get("allow_heavy_verify", False))
        if not allow_heavy_verify:
            heavy_reason = _detect_heavy_local_verify_cmd(str(ch.get("verification_cmd") or ""))
            if heavy_reason:
                return (
                    False,
                    f"Heavy-Verify Gate: Chunk {idx} ('{ch_title}') verification_cmd rejected ({heavy_reason}). "
                    "Scope to modified files (e.g. 'npx eslint <file>', 'npm test -- <file>', 'sh scripts/verify.sh --staged'), "
                    "offload via modal_verify.py / modal_ui_webgl.py, or set 'allow_heavy_verify': true.",
                )
        # Note: verification_cmd is now optional (auto-falls back to deterministic baseline checks)

    if not plan.get("skip_goldfish_preflight"):
        gf_ok, gf_findings = run_goldfish_plan_preflight(plan)
        if not gf_ok:
            return False, f"Goldfish Plan Pre-Flight Gate failed: {'; '.join(gf_findings)}"

    return True, "Valid ForgePlan."


def detect_repo_verification_script(worktree_dir: Path | str) -> Optional[str]:
    """Detect repo-level deterministic verification script if present in worktree.

    Checks if `scripts/verify.sh` exists in the worktree and returns `sh scripts/verify.sh --staged`
    (or `sh scripts/verify.sh` when `FORGE_FULL_REPO_VERIFY=1` is set).
    """
    if not worktree_dir:
        return None
    try:
        wt = Path(worktree_dir)
        script_path = wt / "scripts" / "verify.sh"
        if script_path.is_file():
            if os.environ.get("FORGE_FULL_REPO_VERIFY") == "1":
                return "sh scripts/verify.sh"
            return "sh scripts/verify.sh --staged"
    except Exception:
        pass
    return None


def _resolve_worktree_gitdir(wt: Path) -> Optional[Path]:
    """Resolve the gitdir Path for a worktree or repository (handles both `.git` dir and `gitdir:` file)."""
    try:
        wt_path = Path(wt)
        git_marker = wt_path / ".git"
        if git_marker.is_dir():
            return git_marker.resolve()
        if git_marker.is_file():
            raw_git = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
            if raw_git.startswith("gitdir:"):
                gitdir_str = raw_git[len("gitdir:") :].strip()
                gitdir_path = Path(gitdir_str)
                gitdir_path = (
                    (wt_path / gitdir_path).resolve()
                    if not gitdir_path.is_absolute()
                    else gitdir_path.resolve()
                )
                if gitdir_path.is_dir():
                    return gitdir_path
    except Exception:
        pass
    return None


def _record_worktree_base_head(worktree_dir: Path | str) -> Optional[str]:
    """Record the fresh worktree HEAD SHA into `<gitdir>/forge_base_head` without dirtying git status."""
    try:
        wt = Path(worktree_dir)
        gitdir = _resolve_worktree_gitdir(wt)
        if not gitdir:
            return None
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            sha = proc.stdout.strip()
            (gitdir / "forge_base_head").write_text(f"{sha}\n", encoding="utf-8")
            return sha
    except Exception:
        pass
    return None


def _recover_premature_worktree_commit(worktree_dir: Path | str) -> bool:
    """If the worker prematurely committed inside `worktree_dir`, soft-reset back to `forge_base_head`."""
    try:
        wt = Path(worktree_dir)
        gitdir = _resolve_worktree_gitdir(wt)
        if not gitdir:
            return False
        base_file = gitdir / "forge_base_head"
        if not base_file.is_file():
            return False
        base_head = base_file.read_text(encoding="utf-8", errors="ignore").strip()
        if not base_head:
            return False
        head_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if head_proc.returncode != 0:
            return False
        cur_head = head_proc.stdout.strip()
        if not cur_head or cur_head == base_head:
            return False
        anc_proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base_head, "HEAD"],
            cwd=str(wt),
            capture_output=True,
            timeout=10,
        )
        if anc_proc.returncode != 0:
            return False
        rst_proc = subprocess.run(
            ["git", "reset", "--soft", base_head],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=15,
        )
        return rst_proc.returncode == 0
    except Exception:
        pass
    return False


def _ensure_worktree_ui_node_modules(worktree_dir: Path | str, repo_dir: Optional[Path | str] = None) -> bool:
    """Symlink `node_modules` into an isolated git worktree from the parent repository when present."""
    try:
        wt = Path(worktree_dir).resolve()
        if not wt.is_dir():
            return False

        cand_repos: list[Path] = []
        if repo_dir:
            cand_repos.append(Path(repo_dir).resolve())

        git_marker = wt / ".git"
        common_git_dir: Optional[Path] = None
        gitdir_path = _resolve_worktree_gitdir(wt)
        if git_marker.is_file() and gitdir_path is not None:
            try:
                # Typical layout: <main_repo>/.git/worktrees/<wt_name>
                if gitdir_path.parent.name == "worktrees" and gitdir_path.parent.parent.name == ".git":
                    main_repo = gitdir_path.parent.parent.parent
                    cand_repos.append(main_repo)
                    common_git_dir = gitdir_path.parent.parent
                commondir_file = gitdir_path / "commondir"
                if commondir_file.is_file():
                    c_rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if c_rel:
                        common_git = (gitdir_path / c_rel).resolve()
                        if common_git.name == ".git":
                            cand_repos.append(common_git.parent)
                        common_git_dir = common_git
            except Exception:
                pass
        elif git_marker.is_dir():
            common_git_dir = git_marker

        unique_repos: list[Path] = []
        seen_repos: set[Path] = set()
        for cr in cand_repos:
            try:
                resolved_cr = cr.resolve()
            except Exception:
                resolved_cr = cr
            if resolved_cr not in seen_repos:
                seen_repos.add(resolved_cr)
                unique_repos.append(resolved_cr)

        any_ready = False
        exclude_updated = False
        for rel in (".", "web/ui", "web", "frontend", "ui"):
            wt_sub = wt if rel == "." else (wt / rel)
            if not wt_sub.is_dir():
                continue
            wt_nm = wt_sub / "node_modules"
            if wt_nm.exists():
                any_ready = True
                continue

            sub_cands = [cr / "node_modules" if rel == "." else (cr / rel / "node_modules") for cr in unique_repos]
            if rel == "web/ui":
                sub_cands.append(WORKSPACE_DIR / "repos" / "mirrormere" / "web" / "ui" / "node_modules")
                sub_cands.append(Path("/workspace/repos/mirrormere/web/ui/node_modules"))

            for cand in sub_cands:
                try:
                    if cand.is_dir() and cand.resolve() != wt_nm.resolve():
                        if wt_nm.is_symlink():
                            wt_nm.unlink(missing_ok=True)
                        wt_nm.symlink_to(cand.resolve(), target_is_directory=True)
                        # Ensure git ignores symlinked node_modules even if .gitignore uses trailing-slash 'node_modules/'
                        if not exclude_updated and common_git_dir and common_git_dir.is_dir():
                            try:
                                excl_file = common_git_dir / "info" / "exclude"
                                excl_file.parent.mkdir(parents=True, exist_ok=True)
                                existing_excl = excl_file.read_text(encoding="utf-8", errors="ignore") if excl_file.is_file() else ""
                                if "node_modules" not in [ln.strip() for ln in existing_excl.splitlines()]:
                                    prefix = "\n" if existing_excl and not existing_excl.endswith("\n") else ""
                                    excl_file.write_text(f"{existing_excl}{prefix}node_modules\n", encoding="utf-8")
                                exclude_updated = True
                            except Exception:
                                pass
                        if wt_nm.exists():
                            any_ready = True
                            break
                except Exception:
                    continue
        return any_ready
    except Exception:
        pass
    return False


def _build_fast_staged_verify_cmd(worktree_dir: Path | str, changed_files: Optional[list[str]] = None) -> str:
    """Build a subshell-safe pre-flight verification command for `scripts/verify.sh --staged`.

    When `web/ui/` files are modified and `FORGE_FULL_REPO_VERIFY != 1`, runs fast frontend
    pre-flight checks (`eslint --max-warnings=0` on staged/modified `web/ui/` files, `npm run deadcode` / knip,
    and `npm run typecheck` / `tsc --noEmit`) directly from the worktree root before commit/push,
    avoiding `npm run test:coverage` single-process hangs while keeping heavy Go static analyzers
    (`golangci-lint`, `deadcode`) skipped on non-Go diffs.
    Always resets working directory to `worktree_dir` first so preceding `cd subdir` segments
    cannot break relative paths.
    """
    wt = Path(worktree_dir).resolve()
    q_wt = f'"{wt}"'
    if os.environ.get("FORGE_FULL_REPO_VERIFY") == "1":
        return f"(cd {q_wt} && sh scripts/verify.sh)"

    norm_files: list[str] = []
    for f in (changed_files or []):
        nf = str(f or "").strip().replace("\\", "/")
        while nf.startswith("./"):
            nf = nf[2:]
        if nf and nf not in norm_files:
            norm_files.append(nf)

    ui_files = [f for f in norm_files if f.startswith("web/ui/")]
    ui_pkg_json = wt / "web" / "ui" / "package.json"
    if ui_files and ui_pkg_json.is_file():
        non_ui_files = [f for f in norm_files if not f.startswith("web/ui/")]
        ui_rel_lint = [
            f[len("web/ui/") :]
            for f in ui_files
            if f.endswith((".ts", ".tsx", ".js", ".mjs", ".cjs"))
            and (wt / f).is_file()
        ]
        full_ui_lint = any(
            f in ("web/ui/eslint.config.js", "web/ui/package.json", "web/ui/package-lock.json", "scripts/verify.sh")
            for f in norm_files
        )
        ui_subcmds: list[str] = []
        if full_ui_lint:
            ui_subcmds.append("npm run lint")
        elif ui_rel_lint:
            quoted_lint = " ".join(f'"{uf}"' for uf in ui_rel_lint)
            ui_subcmds.append(f"npx --no-install eslint --max-warnings=0 {quoted_lint}")
        ui_subcmds.append("npm run deadcode")
        ui_subcmds.append("npm run typecheck")
        fast_ui_cmd = f"(cd {q_wt}/web/ui && {' && '.join(ui_subcmds)})"
        if not (wt / "web" / "ui" / "node_modules").exists():
            _ensure_worktree_ui_node_modules(wt)
        if not (wt / "web" / "ui" / "node_modules").exists() and (wt / "scripts" / "verify.sh").is_file():
            return f"(cd {q_wt} && sh scripts/verify.sh --staged)"
        if non_ui_files and (wt / "scripts" / "verify.sh").is_file():
            from tools.modal_verify import should_run_go_verification

            non_ui_non_json = [f for f in non_ui_files if not f.lower().endswith(".json")]
            run_go_verify = (
                should_run_go_verification(non_ui_non_json, cwd=wt)
                if non_ui_non_json
                else should_run_go_verification(non_ui_files, cwd=wt)
                and any(
                    k in f.lower()
                    for f in non_ui_files
                    for k in ("openapi", "swagger", "oapi-codegen", ".golangci")
                )
            )
            if run_go_verify:
                return f"{fast_ui_cmd} && (cd {q_wt} && sh scripts/verify.sh --staged)"
            py_non_ui = [f for f in non_ui_files if f.endswith(".py")]
            if py_non_ui:
                py_default_cmd = build_default_verification_cmd(py_non_ui, worktree_dir=None)
                if py_default_cmd and py_default_cmd != "true":
                    return f"{fast_ui_cmd} && (cd {q_wt} && {py_default_cmd})"
        return fast_ui_cmd

    return f"(cd {q_wt} && sh scripts/verify.sh --staged)"


def build_default_verification_cmd(target_files: list[str], worktree_dir: Optional[Path | str] = None) -> str:
    """Synthesize a deterministic baseline verification command when `verification_cmd` is omitted."""
    cmds: list[str] = []
    py_files = [str(f).strip() for f in target_files if str(f).strip().endswith(".py")]
    ui_files = [
        str(f).strip().replace("\\", "/").lstrip("./")
        for f in target_files
        if str(f).strip().replace("\\", "/").lstrip("./").startswith("web/ui/")
    ]

    if py_files:
        quoted_py = " ".join(f'"{f}"' for f in py_files)
        cmds.append(f"python3 -m py_compile {quoted_py}")

        # Find matching or explicitly targeted test files
        test_files: list[str] = []
        for f in py_files:
            norm_f = Path(f.replace("\\", "/")).as_posix()
            p = Path(norm_f)
            if p.name.startswith("test_") or p.name.endswith("_test.py"):
                if norm_f not in test_files:
                    test_files.append(norm_f)
            else:
                cand = p.parent / f"test_{p.name}"
                cand_norm = cand.as_posix()
                if worktree_dir and (Path(worktree_dir) / cand).exists():
                    if cand_norm not in test_files:
                        test_files.append(cand_norm)
                elif (WORKSPACE_DIR / cand).exists():
                    if cand_norm not in test_files:
                        test_files.append(cand_norm)

        if test_files:
            quoted_tests = " ".join(f'"{tf}"' for tf in test_files)
            has_duplicate_basenames = len({Path(tf).name for tf in test_files}) < len(test_files)
            if has_duplicate_basenames:
                cmds.append(f"pytest --import-mode=importlib {quoted_tests}")
            else:
                cmds.append(f"pytest {quoted_tests}")

    if ui_files and worktree_dir and (Path(worktree_dir) / "web" / "ui" / "package.json").is_file():
        wt_p = Path(worktree_dir)
        ui_lint_targets = [
            uf[len("web/ui/") :]
            for uf in ui_files
            if uf.endswith((".ts", ".tsx", ".js", ".mjs", ".cjs"))
        ]
        ui_parts: list[str] = []
        if ui_lint_targets:
            q_lint = " ".join(f'"{u}"' for u in ui_lint_targets)
            ui_parts.append(f"npx --no-install eslint --max-warnings=0 {q_lint}")
        else:
            ui_parts.append("npm run lint")
        ui_parts.append("npm run deadcode")
        ui_parts.append("npm run typecheck")
        ui_test_targets: list[str] = []
        for uf in ui_files:
            rel_u = uf[len("web/ui/") :]
            if ".test." in rel_u or ".spec." in rel_u:
                if rel_u not in ui_test_targets:
                    ui_test_targets.append(rel_u)
            else:
                stem, ext = os.path.splitext(rel_u)
                for cand_ext in (f".test{ext}", ".test.tsx", ".test.ts"):
                    cand_rel = f"{stem}{cand_ext}"
                    if (wt_p / "web" / "ui" / cand_rel).is_file() and cand_rel not in ui_test_targets:
                        ui_test_targets.append(cand_rel)
        if ui_test_targets:
            q_utests = " ".join(f'"{ut}"' for ut in ui_test_targets)
            ui_parts.append(f"npx vitest run {q_utests}")
        cmds.append(f"(cd web/ui && {' && '.join(ui_parts)})")

    if worktree_dir:
        repo_verify = detect_repo_verification_script(worktree_dir)
        if repo_verify and "scripts/verify.sh" not in " ".join(cmds):
            cmds.append(repo_verify)

    if not cmds:
        return "true"

    return " && ".join(cmds)


_IVY_REPO_BASENAMES = frozenset({"ivy-agent", "discord-ivy-agent"})
_ZERO_VULCAN_REPO_BASENAMES = frozenset({"workspace", "zero-agent", "discord-agy-agent"})
_IVY_LIVE_EXACT_MODULES = frozenset({
    "ivy_daemon.py",
    "channel_history.py",
    "outbox.py",
    "memory_recall.py",
    "forge.py",
})
_ZERO_ONLY_BRIDGE_MODULES = frozenset({
    "bridge_voice.py",
    "bridge_pulse.py",
    "bridge_watchdog.py",
    "memory_recall.py",
    "classifier.py",
    "bridge_ambient.py",
})
_SHARED_LIVE_EXACT_MODULES = frozenset({
    "channel_history.py",
    "outbox.py",
    "forge.py",
})
_RELOAD_AGENT_ORDER = ("zero", "vulcan", "ivy")
_BRIEF_GATE_ONLY_MODULES = frozenset({"actions.py", "gate.py", "watchdog.py"})
_BRIEF_READER_ONLY_MODULES = frozenset({
    "watchers.py",
    "router.py",
    "harness.py",
    "tasks.py",
    "timer_runner.py",
    "replay.py",
    "cli.py",
})
_BRIEF_SHARED_MODULES = frozenset({"daemon.py", "config.py", "queue.py", "__init__.py"})
_BRIEF_RELOAD_MODE_ORDER = ("gate", "reader")
_BRIDGE_RELOAD_SUMMARIES = {
    "zero": "**Approve Action:** Reloads the Zero Discord bridge in-place to activate the update.",
    "vulcan": "**Approve Action:** Reloads the Vulcan FORGE bridge in-place to activate the update.",
    "ivy": "**Approve Action:** Reloads the Ivy Discord bridge in-place to activate the update.",
    "all": "**Approve Action:** Reloads Zero, Vulcan, and Ivy Discord bridges in-place together.",
}


def _detect_reload_target_agents(
    repo: str,
    files: list[str],
    *,
    explicit_touches_core_bridge: bool = False,
    origin_channel_id: int | None = None,
) -> list[str]:
    """Return deduplicated affected live agents ordered ['zero', 'vulcan', 'ivy'] from repo + file paths."""
    repo_base = _normalize_repo_basename(repo)
    is_ivy_repo = repo_base in _IVY_REPO_BASENAMES
    is_zero_vulcan_repo = (
        not repo_base
        or repo_base in _ZERO_VULCAN_REPO_BASENAMES
        or repo_base.startswith("forge-wt-")
    )

    detected: set[str] = set()
    for tf in files or []:
        norm = str(tf or "").strip().replace("\\", "/")
        if not norm:
            continue
        clean_norm = norm.lstrip("./")
        name = Path(clean_norm).name.lower()
        if not name.endswith(".py"):
            continue
        if name.startswith("test_") or name.endswith("_test.py"):
            continue

        is_ivy_path = clean_norm.startswith("repos/ivy-agent/") or "/repos/ivy-agent/" in f"/{clean_norm}"
        if is_ivy_repo or is_ivy_path:
            if name in _IVY_LIVE_EXACT_MODULES or name.startswith("bridge"):
                detected.add("ivy")
            continue

        if is_zero_vulcan_repo:
            if name in _ZERO_ONLY_BRIDGE_MODULES:
                detected.add("zero")
            elif name.startswith("bridge"):
                detected.add("zero")
                detected.add("vulcan")
                detected.add("ivy")
            elif name in _SHARED_LIVE_EXACT_MODULES:
                detected.add("zero")
                detected.add("vulcan")

    if explicit_touches_core_bridge and not detected:
        try:
            cid_int = int(origin_channel_id) if origin_channel_id is not None else None
        except (TypeError, ValueError):
            cid_int = None
        if cid_int == FORGE_CHANNEL_ID:
            detected.add("vulcan")
        elif cid_int == BASEBALL_CHANNEL_ID:
            detected.add("ivy")
        else:
            detected.add("zero")

    return [agent for agent in _RELOAD_AGENT_ORDER if agent in detected]


def _detect_build_reload_agents(
    build: sqlite3.Row | dict,
    chunks: list[sqlite3.Row | dict] | tuple[sqlite3.Row | dict, ...],
) -> list[str]:
    """Resolve affected live bridge agents ['zero', 'vulcan', 'ivy'] for a persisted build and its chunks."""
    plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
    if isinstance(plan_meta, dict) and bool(plan_meta.get("skip_auto_reload")):
        return []

    chunk_list = list(chunks or [])
    merged_chunks = [
        c for c in chunk_list if str(_row_get(c, "status") or "").strip().lower() == "merged"
    ]
    target_chunks = merged_chunks if merged_chunks else chunk_list

    build_repo = str(_row_get(build, "repo") or WORKSPACE_DIR).strip()
    origin_raw = _row_get(build, "origin_thread_id") or _row_get(build, "origin_channel_id")
    try:
        origin_cid: int | None = int(origin_raw) if origin_raw is not None else None
    except (TypeError, ValueError):
        origin_cid = None

    detected: set[str] = set()
    for ch in target_chunks:
        ch_repo = str(_row_get(ch, "repo") or build_repo).strip()
        raw_files = _parse_json_value(_row_get(ch, "target_files_json"), None)
        if raw_files is None:
            raw_files = _row_get(ch, "target_files") or []
        ch_files = _normalize_file_list(raw_files)
        for agent in _detect_reload_target_agents(
            ch_repo,
            ch_files,
            explicit_touches_core_bridge=False,
            origin_channel_id=origin_cid,
        ):
            detected.add(agent)

    if not detected and bool(_row_get(build, "touches_core_bridge", 0)):
        for agent in _detect_reload_target_agents(
            build_repo,
            [],
            explicit_touches_core_bridge=True,
            origin_channel_id=origin_cid,
        ):
            detected.add(agent)

    return [agent for agent in _RELOAD_AGENT_ORDER if agent in detected]


def _detect_brief_reload_modes(
    build: sqlite3.Row | dict,
    chunks: list[sqlite3.Row | dict] | tuple[sqlite3.Row | dict, ...],
) -> list[str]:
    """Resolve affected BRIEF daemon modes ['gate', 'reader'] for a persisted build and its chunks."""
    plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
    if isinstance(plan_meta, dict) and bool(plan_meta.get("skip_auto_reload")):
        return []

    chunk_list = list(chunks or [])
    merged_chunks = [
        c for c in chunk_list if str(_row_get(c, "status") or "").strip().lower() == "merged"
    ]
    target_chunks = merged_chunks if merged_chunks else chunk_list
    build_repo = str(_row_get(build, "repo") or WORKSPACE_DIR).strip()

    detected: set[str] = set()
    for ch in target_chunks:
        ch_repo = str(_row_get(ch, "repo") or build_repo).strip()
        repo_base = _normalize_repo_basename(ch_repo)
        is_zero_vulcan_repo = (
            not repo_base
            or repo_base in _ZERO_VULCAN_REPO_BASENAMES
            or repo_base.startswith("forge-wt-")
        )
        if not is_zero_vulcan_repo:
            continue

        raw_files = _parse_json_value(_row_get(ch, "target_files_json"), None)
        if raw_files is None:
            raw_files = _row_get(ch, "target_files") or []
        ch_files = _normalize_file_list(raw_files)

        for tf in ch_files:
            norm = str(tf or "").strip().replace("\\", "/")
            if not norm:
                continue
            clean_norm = norm.lstrip("./")
            lower_norm = clean_norm.lower()
            if lower_norm.startswith("repos/ivy-agent/") or "/repos/ivy-agent/" in f"/{lower_norm}":
                continue
            if lower_norm.startswith("tests/") or "/tests/" in f"/{lower_norm}":
                continue
            name = Path(clean_norm).name.lower()
            if not name.endswith(".py"):
                continue
            if name.startswith("test_") or name.endswith("_test.py"):
                continue

            if lower_norm == "tools/daemon_singleton.py" or lower_norm.endswith("/tools/daemon_singleton.py"):
                detected.add("gate")
                detected.add("reader")
                continue

            if lower_norm.startswith("tools/brief/") or "/tools/brief/" in f"/{lower_norm}":
                if name in _BRIEF_GATE_ONLY_MODULES:
                    detected.add("gate")
                elif name in _BRIEF_READER_ONLY_MODULES:
                    detected.add("reader")
                elif name in _BRIEF_SHARED_MODULES:
                    detected.add("gate")
                    detected.add("reader")
                else:
                    detected.add("gate")
                    detected.add("reader")

    return [mode for mode in _BRIEF_RELOAD_MODE_ORDER if mode in detected]


def _detect_touches_core_bridge(plan: dict) -> bool:
    """Detect whether any chunk targets live Zero, Vulcan, or Ivy runtime files."""
    if not isinstance(plan, dict) or plan.get("skip_auto_reload"):
        return False
    default_repo = str(plan.get("repo") or "/workspace").strip()
    origin_cid = plan.get("origin_thread_id") or plan.get("origin_channel_id")
    for ch in plan.get("chunks") or []:
        if not isinstance(ch, dict):
            continue
        ch_repo = str(ch.get("repo") or default_repo).strip()
        ch_files = _normalize_file_list(ch.get("target_files", []))
        if _detect_reload_target_agents(
            ch_repo,
            ch_files,
            explicit_touches_core_bridge=False,
            origin_channel_id=origin_cid,
        ):
            return True
    return bool(plan.get("touches_core_bridge"))


def _is_auto_reload_on_bridge_merge_enabled(build: sqlite3.Row | dict | None = None) -> bool:
    """Return True when post-merge idle-gated auto-reload is enabled (defaults to True)."""
    if build is not None:
        plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
        if isinstance(plan_meta, dict) and bool(plan_meta.get("skip_auto_reload")):
            return False
    try:
        from tools.bridge_state import get_runtime_rules

        rules = get_runtime_rules()
        if isinstance(rules, dict) and "auto_reload_on_bridge_merge" in rules:
            val = rules.get("auto_reload_on_bridge_merge")
            if isinstance(val, str):
                return val.strip().lower() not in ("false", "0", "no", "off")
            return bool(val)
    except Exception:
        pass
    return True


def _is_restart_container_payload(payload: dict) -> bool:
    """Return True if a bridge_reload payload explicitly requests a full Docker container restart."""
    if not isinstance(payload, dict):
        return False
    raw_rc = payload.get("restart_container")
    if isinstance(raw_rc, bool):
        return raw_rc
    return str(raw_rc or "").strip().lower() in ("true", "1", "yes")

_CARBON_PREFLIGHT_NOTES_HEADER = "### Carbon (High) Pre-Flight Review Notes:"


def _row_get(row: sqlite3.Row | dict | Any, key: str, default: Any = None) -> Any:
    """Safely read a field from either a dict or a sqlite3.Row."""
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key] if key in row.keys() else default
    except Exception:
        return default


def _parse_json_value(raw: Any, default: Any) -> Any:
    """Decode a JSON string or return an already-parsed value, falling back to `default`."""
    if raw is None:
        return default
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return default
        try:
            return json.loads(stripped)
        except Exception:
            return default
    return raw


def should_run_carbon_preflight(build: sqlite3.Row | dict, chunks: list[sqlite3.Row | dict]) -> bool:
    """Return True if the build qualifies for a Gemini 4 Carbon (High) pre-flight architectural review."""
    raw_plan = _row_get(build, "plan_json")
    plan_obj = _parse_json_value(raw_plan, {})
    if isinstance(plan_obj, dict):
        if plan_obj.get("review_spec") is False:
            return False
        if plan_obj.get("review_spec") is True:
            return True

    if len(chunks) >= 3 or bool(_row_get(build, "touches_core_bridge", 0)):
        return True

    ws_prefix = f"{str(WORKSPACE_DIR).rstrip('/')}/"
    for chunk in chunks:
        raw_tf = _row_get(chunk, "target_files_json")
        if raw_tf is None:
            raw_tf = _row_get(chunk, "target_files")
        tf_val = _parse_json_value(raw_tf, [])
        for tf in _normalize_file_list(tf_val):
            norm = tf.replace("\\", "/")
            if norm.startswith(ws_prefix):
                norm = norm[len(ws_prefix):]
            if any(norm == core_path or norm.startswith(core_path) for core_path in CORE_INFRA_PREFLIGHT_PATHS):
                return True

    return False


def apply_carbon_preflight_refinements(
    build_id: str,
    review_payload: dict,
    db_path: Path | str = FORGE_DB_PATH,
) -> int:
    """Apply Carbon (High) pre-flight review notes and target_symbols to pending chunks for `build_id`."""
    if not isinstance(review_payload, dict):
        return 0
    refinements = review_payload.get("chunk_refinements")
    if not isinstance(refinements, dict) or not refinements:
        return 0

    refined_count = 0
    with get_db_connection(db_path) as conn:
        pending_rows = conn.execute(
            "SELECT id, instructions, target_symbols_json FROM forge_chunks WHERE build_id = ? AND status = 'pending'",
            (build_id,),
        ).fetchall()
        pending_by_id = {row["id"]: row for row in pending_rows}

        for chunk_id, ref in refinements.items():
            row = pending_by_id.get(str(chunk_id))
            if row is None or not isinstance(ref, dict):
                continue

            raw_notes = ref.get("review_notes")
            if not raw_notes:
                raw_notes = ref.get("append_instructions")
            if isinstance(raw_notes, list):
                notes_text = "\n".join(str(item).strip() for item in raw_notes if str(item).strip()).strip()
            elif isinstance(raw_notes, str):
                notes_text = raw_notes.strip()
            else:
                notes_text = ""

            curr_instructions = row["instructions"] or ""
            new_instructions = curr_instructions
            changed = False
            if notes_text and _CARBON_PREFLIGHT_NOTES_HEADER not in curr_instructions:
                new_instructions = f"{curr_instructions}\n\n{_CARBON_PREFLIGHT_NOTES_HEADER}\n{notes_text}"
                changed = True

            raw_curr_syms = _parse_json_value(row["target_symbols_json"], [])
            curr_syms = _normalize_target_symbols(raw_curr_syms)
            extra_syms_raw = ref.get("target_symbols")
            extra_syms = _normalize_target_symbols(extra_syms_raw) if extra_syms_raw else []
            merged_syms = list(curr_syms)
            syms_changed = False
            for sym in extra_syms:
                if sym not in merged_syms:
                    merged_syms.append(sym)
                    syms_changed = True
            if syms_changed:
                changed = True

            if changed:
                conn.execute(
                    "UPDATE forge_chunks SET instructions = ?, target_symbols_json = ? WHERE id = ? AND build_id = ? AND status = 'pending'",
                    (
                        new_instructions,
                        json.dumps(merged_syms) if syms_changed else (row["target_symbols_json"] or "[]"),
                        row["id"],
                        build_id,
                    ),
                )
                refined_count += 1

    return refined_count


def _build_carbon_preflight_prompt(
    build_id: str,
    build: sqlite3.Row | dict,
    chunks: list[sqlite3.Row | dict],
) -> str:
    """Build a concise architectural review prompt for Gemini 4 Carbon (High)."""
    build_title = str(_row_get(build, "title") or "").strip()
    objective = str(_row_get(build, "objective") or build_title).strip()
    repo = str(_row_get(build, "repo") or "/workspace").strip()

    lines = [
        "You are performing a fast read-only pre-flight architectural spec review for a FORGE build.",
        "Do NOT modify any files or run destructive commands.",
        "Audit all chunks for cross-chunk contract mismatches, missing edge cases, or verification gaps.",
        "Return concise JSON directly from the provided plan and context without lengthy multi-step repository scans so the 90-second pre-flight budget is respected.",
        "",
        f"Build ID: {build_id}",
        f"Build Title: {build_title}",
        f"Objective: {objective}",
        f"Repository: {repo}",
        "",
        "Chunks:",
    ]

    for idx, ch in enumerate(chunks):
        c_id = str(_row_get(ch, "id") or f"{build_id}-c{idx}")
        c_title = str(_row_get(ch, "title") or "").strip()
        c_status = str(_row_get(ch, "status") or "pending").strip()
        raw_tf = _row_get(ch, "target_files_json")
        if raw_tf is None:
            raw_tf = _row_get(ch, "target_files")
        t_files = _normalize_file_list(_parse_json_value(raw_tf, []))
        raw_ts = _row_get(ch, "target_symbols_json")
        if raw_ts is None:
            raw_ts = _row_get(ch, "target_symbols")
        t_syms = _normalize_target_symbols(_parse_json_value(raw_ts, []))
        v_cmd = str(_row_get(ch, "verification_cmd") or "").strip()
        c_instr = str(_row_get(ch, "instructions") or "").strip()
        if len(c_instr) > 6000:
            c_instr = c_instr[:6000] + "\n... (truncated)"
        lines.extend([
            "---",
            f"Chunk ID: {c_id} (index {idx}, status={c_status})",
            f"Title: {c_title}",
            f"Target Files: {json.dumps(t_files)}",
            f"Target Symbols: {json.dumps(t_syms)}",
            f"Verification Command: {v_cmd or '(auto-baseline)'}",
            "Instructions:",
            c_instr,
        ])

    lines.extend([
        "---",
        "",
        "Output ONLY a JSON object (no markdown prose outside the JSON):",
        "{",
        '  "summary": "...",',
        '  "chunk_refinements": {',
        '    "<chunk_id>": {',
        '      "review_notes": "bulleted edge cases/constraints to enforce",',
        '      "target_symbols": {"path/to/file.py": ["OptionalExtraSymbol"]}',
        "    }",
        "  }",
        "}",
        'Return "chunk_refinements": {} if no refinements are needed.',
    ])
    return "\n".join(lines)


def _parse_json_object_from_text(text: str) -> Optional[dict[str, Any]]:
    """Extract a JSON object from plain JSON, fenced code blocks, or mixed assistant text."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None

    try:
        direct = json.loads(stripped)
        if isinstance(direct, dict):
            return direct
    except Exception:
        pass

    for match in re.finditer(r"```(?:json)?\s*\n?(.*?)```", stripped, flags=re.DOTALL | re.IGNORECASE):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass

    decoder = json.JSONDecoder()
    fallback_dict: Optional[dict[str, Any]] = None
    idx = 0
    while idx < len(stripped):
        pos = stripped.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end_pos = decoder.raw_decode(stripped, pos)
            if isinstance(obj, dict):
                if "chunk_refinements" in obj or "summary" in obj:
                    return obj
                if fallback_dict is None:
                    fallback_dict = obj
            idx = max(pos + 1, end_pos)
        except Exception:
            idx = pos + 1
    return fallback_dict


def _extract_stream_json_assistant_text(raw_output: str) -> tuple[str, Optional[str]]:
    """Extract assistant text and conversation_id from `agy --output-format=stream-json` output."""
    if not raw_output:
        return "", None

    conv_id: Optional[str] = None
    agent_chunks: list[str] = []
    result_text = ""
    saw_stream_event = False

    for line in raw_output.splitlines():
        line_s = line.strip()
        if not line_s.startswith("{"):
            continue
        try:
            ev = json.loads(line_s)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue

        cid = ev.get("conversation_id")
        if not cid and isinstance(ev.get("result"), dict):
            cid = ev["result"].get("conversation_id")
        if cid and not conv_id:
            conv_id = str(cid)

        ev_type = ev.get("event") or ev.get("type")
        if (
            ev_type
            in (
                "init",
                "result",
                "step_update",
                "tool",
                "tool_call",
                "tool_use",
                "content",
                "message",
                "text",
                "delta",
                "assistant",
            )
            or "step_update" in ev
            or "result" in ev
        ):
            saw_stream_event = True

        if ev_type == "result" or "result" in ev:
            res = ev.get("result")
            if isinstance(res, dict) and isinstance(res.get("response"), str) and res["response"].strip():
                result_text = res["response"].strip()
            elif isinstance(ev.get("response"), str) and ev["response"].strip():
                result_text = ev["response"].strip()

        if ev_type == "step_update" or "step_update" in ev:
            step = ev.get("step_update")
            if isinstance(step, dict):
                stype = step.get("step_type")
                tname = step.get("tool_name") or (step.get("tool_info") or {}).get("name")
                if stype == "tool" or tname:
                    agent_chunks.clear()
                elif stype == "agent_response":
                    delta = step.get("text_delta") or step.get("text") or step.get("content")
                    if isinstance(delta, str) and delta:
                        agent_chunks.append(delta)
        elif ev_type in ("tool", "tool_call", "tool_use"):
            agent_chunks.clear()
        elif ev_type in ("content", "message", "text", "delta"):
            delta = ev.get("content") or ev.get("text") or ev.get("delta")
            if isinstance(delta, str) and delta:
                agent_chunks.append(delta)
        elif ev_type == "assistant" and isinstance(ev.get("message"), dict):
            msg_content = ev["message"].get("content")
            if isinstance(msg_content, str) and msg_content:
                agent_chunks.append(msg_content)
            elif isinstance(msg_content, list):
                for block in msg_content:
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                        agent_chunks.append(block["text"])

    streamed_text = "".join(agent_chunks).strip()
    if result_text and (_parse_json_object_from_text(result_text) is not None or not streamed_text):
        return result_text, conv_id
    if streamed_text:
        return streamed_text, conv_id
    if result_text:
        return result_text, conv_id
    if not saw_stream_event:
        return raw_output.strip(), conv_id
    return "", conv_id


COMPLETED_WIDGET_TTL_SECONDS = 3600.0
_WIDGET_CLAIM_SENTINEL = -1
_WIDGET_CLAIM_TTL_SECONDS = 30.0
_WIDGET_BACKFILL_GRACE_SECONDS = 15.0


def _compact_diff_stat(diff_stat: str) -> str:
    """Condense `1 file changed, 165 insertions(+), 609 deletions(-)` into `+165/-609`."""
    if not diff_stat:
        return ""
    ins = re.search(r"(\d+)\s+insertion", diff_stat)
    dels = re.search(r"(\d+)\s+deletion", diff_stat)
    if ins or dels:
        i_val = ins.group(1) if ins else "0"
        d_val = dels.group(1) if dels else "0"
        return f"+{i_val}/-{d_val}"
    return diff_stat.strip()[:28]


def extract_live_chunk_telemetry(line: str, step_count: int = 0) -> tuple[Optional[str], int]:
    """Parse a single `agy --output-format=stream-json` line into a concise live status string and updated step count.

    Returns (status_string_or_None, updated_step_count).
    """
    s = line.strip()
    if not s.startswith("{"):
        return None, step_count
    try:
        ev = json.loads(s)
    except Exception:
        return None, step_count
    if not isinstance(ev, dict):
        return None, step_count

    ev_name = ev.get("event") or ev.get("type")
    if ev_name != "step_update":
        return None, step_count

    step = ev.get("step_update")
    if not isinstance(step, dict):
        return None, step_count

    stype = step.get("step_type")
    sstate = step.get("state")
    tname = step.get("tool_name") or (step.get("tool_info") or {}).get("name")

    if (stype in ("tool", "system_message", "system") or tname) and sstate != "DONE":
        step_count += 1
        tinfo = step.get("tool_info") or {}
        params = tinfo.get("parameters") or {}
        action = f"Calling `{tname or 'tool'}`"
        if tname == "run_command":
            summary = str(params.get("toolSummary") or "").strip()
            cmd_line = str(params.get("CommandLine") or "").strip().splitlines()[0] if params.get("CommandLine") else ""
            if summary:
                action = f"Running: {summary[:55]}"
            elif cmd_line:
                action = f"Running `{cmd_line[:50]}`"
            else:
                action = "Running command..."
        elif tname in ("read_file", "view_file"):
            p_val = params.get("Path") or params.get("AbsolutePath") or ""
            fname = Path(str(p_val)).name if p_val else "file"
            action = f"Reading `{fname}`"
        elif tname in ("edit_file", "replace_file_content", "multi_replace_file_content"):
            p_val = params.get("Path") or params.get("TargetFile") or ""
            fname = Path(str(p_val)).name if p_val else "file"
            action = f"Editing `{fname}`"
        elif tname in ("write_file", "write_to_file"):
            p_val = params.get("Path") or params.get("TargetFile") or ""
            fname = Path(str(p_val)).name if p_val else "file"
            action = f"Writing `{fname}`"
        elif tname in ("grep_search", "find_by_name"):
            q_val = str(params.get("Query") or params.get("Pattern") or "").strip()
            action = f"Searching `{q_val[:40]}`" if q_val else f"Running `{tname}`"

        thought_raw = str(step.get("thinking") or step.get("thought") or "").strip()
        thought_snip = ""
        if thought_raw:
            last_line = [ln.strip() for ln in thought_raw.splitlines() if ln.strip()][-1]
            clean_t = re.sub(r"[*_`#]+", "", last_line).strip()
            if clean_t:
                thought_snip = f" — *\"{clean_t[:55]}\"*"
        return f"Step {step_count} · {action}{thought_snip}", step_count

    # Also capture standalone thinking / reasoning updates or final response drafting
    thought_delta = str(step.get("thinking_delta") or step.get("thinking") or step.get("thought") or "").strip()
    if thought_delta:
        lines_t = [ln.strip() for ln in thought_delta.splitlines() if ln.strip()]
        if lines_t:
            clean_t = re.sub(r"[*_`#]+", "", lines_t[-1]).strip()
            if len(clean_t) >= 8:
                prefix = f"Step {step_count} · " if step_count > 0 else ""
                return f"{prefix}Thinking — *\"{clean_t[:65]}\"*", step_count

    if stype == "agent_response" and sstate != "DONE":
        delta = str(step.get("text_delta") or step.get("text") or "").strip()
        if delta:
            prefix = f"Step {step_count} · " if step_count > 0 else ""
            return f"{prefix}Summarizing chunk changes...", step_count

    return None, step_count


def record_forge_telemetry(
    build_id: str,
    chunk_id: str,
    conv_id: str | None,
    model: str,
    role: str = "worker",
    elapsed_s: float = 0.0,
    db_path: Path | None = None,
) -> dict:
    """Record Vulcan worker or Maker-Checker reviewer token usage into telemetry.db."""
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    thinking_tokens = 0
    total_tokens = 0

    # 1. Attempt extracting token usage via tools.backfill_telemetry.extract_sqlite_step_tokens
    if conv_id:
        try:
            from tools.backfill_telemetry import extract_sqlite_step_tokens
            step_tokens = extract_sqlite_step_tokens(conv_id)
            if isinstance(step_tokens, dict) and step_tokens:
                if "input_tokens" in step_tokens or "total_tokens" in step_tokens:
                    input_tokens = int(step_tokens.get("input_tokens") or 0)
                    output_tokens = int(step_tokens.get("output_tokens") or 0)
                    cache_read_tokens = int(step_tokens.get("cache_read_tokens") or 0)
                    thinking_tokens = int(step_tokens.get("thinking_tokens") or 0)
                    total_tokens = int(step_tokens.get("total_tokens") or (input_tokens + output_tokens))
                else:
                    input_tokens = sum(int(s.get("input_tokens") or 0) for s in step_tokens.values() if isinstance(s, dict))
                    output_tokens = sum(int(s.get("output_tokens") or 0) for s in step_tokens.values() if isinstance(s, dict))
                    cache_read_tokens = sum(int(s.get("cache_read_tokens") or 0) for s in step_tokens.values() if isinstance(s, dict))
                    thinking_tokens = sum(int(s.get("thinking_tokens") or 0) for s in step_tokens.values() if isinstance(s, dict))
                    total_tokens = sum(int(s.get("total_tokens") or 0) for s in step_tokens.values() if isinstance(s, dict))
                    if total_tokens == 0:
                        total_tokens = input_tokens + output_tokens
        except Exception:
            pass

    # 2. Transcript size estimation fallback if conv_id is missing/empty or sqlite tokens were 0
    if total_tokens == 0:
        tpath: Optional[Path] = None
        brain_base = Path("/root/.gemini/antigravity-cli/brain")
        if conv_id and brain_base.exists():
            direct_tpath = brain_base / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            if direct_tpath.exists():
                tpath = direct_tpath
            else:
                matches = list(brain_base.glob(f"*{conv_id[:8]}*/**/transcript.jsonl"))
                if matches:
                    tpath = matches[0]

        if tpath and tpath.exists():
            try:
                from tools.backfill_telemetry import extract_turns_from_transcript
                turns, _, _, _ = extract_turns_from_transcript(str(tpath), conv_id=conv_id)
                if turns:
                    input_tokens = sum(int(t.get("input_tokens") or 0) for t in turns)
                    output_tokens = sum(int(t.get("output_tokens") or 0) for t in turns)
                    cache_read_tokens = sum(int(t.get("cache_read_tokens") or 0) for t in turns)
                    thinking_tokens = sum(int(t.get("thinking_tokens") or 0) for t in turns)
                    total_tokens = sum(int(t.get("total_tokens") or 0) for t in turns)
            except Exception:
                pass

            if total_tokens == 0:
                try:
                    fsize = tpath.stat().st_size
                    est = max(100, fsize // 4)
                    input_tokens = int(est * 0.8)
                    output_tokens = int(est * 0.2)
                    thinking_tokens = int(est * 0.05)
                    total_tokens = input_tokens + output_tokens
                except Exception:
                    pass

        # Fallback estimation if conv_id is missing/empty or no on-disk transcript was found
        if total_tokens == 0:
            if elapsed_s > 0:
                input_tokens = max(1000, int(elapsed_s * 50))
                output_tokens = max(200, int(elapsed_s * 15))
                thinking_tokens = max(100, int(elapsed_s * 10))
                total_tokens = input_tokens + output_tokens
            else:
                input_tokens = 1200
                output_tokens = 300
                thinking_tokens = 150
                total_tokens = input_tokens + output_tokens

    effective_conv_id = conv_id or f"forge-{build_id}-{chunk_id}"
    ch_name = f"forge:{build_id}:{chunk_id}:{role}"
    ts = time.time()

    # 3. Insert row into telemetry database token_usage table
    target_db = Path(db_path) if db_path else (DATA_DIR / "telemetry.db")
    try:
        target_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(target_db), timeout=15.0) as tconn:
            try:
                from tools.backfill_telemetry import init_db as init_telemetry_db
                init_telemetry_db(tconn)
            except Exception:
                tconn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS token_usage (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp REAL NOT NULL,
                        channel_id INTEGER,
                        channel_name TEXT,
                        parent_channel_id INTEGER,
                        parent_channel_name TEXT,
                        is_thread INTEGER DEFAULT 0,
                        thread_id INTEGER,
                        conv_id TEXT,
                        mode TEXT,
                        input_tokens INTEGER DEFAULT 0,
                        output_tokens INTEGER DEFAULT 0,
                        cache_read_tokens INTEGER DEFAULT 0,
                        thinking_tokens INTEGER DEFAULT 0,
                        total_tokens INTEGER DEFAULT 0,
                        is_backfill INTEGER DEFAULT 0
                    );
                    """
                )
            tconn.execute(
                """
                INSERT INTO token_usage (
                    timestamp, channel_id, channel_name,
                    parent_channel_id, parent_channel_name,
                    is_thread, thread_id, conv_id, mode,
                    input_tokens, output_tokens, cache_read_tokens,
                    thinking_tokens, total_tokens, is_backfill
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ts,
                    int(FORGE_CHANNEL_ID),
                    ch_name,
                    int(FORGE_CHANNEL_ID),
                    "forge",
                    0,
                    None,
                    effective_conv_id,
                    "forge",
                    input_tokens,
                    output_tokens,
                    cache_read_tokens,
                    thinking_tokens,
                    total_tokens,
                    0,
                ),
            )
            tconn.commit()
    except Exception as e:
        print(f"[FORGE] Warning: failed recording telemetry to {target_db}: {e}", file=sys.stderr)

    return {
        "timestamp": ts,
        "channel_id": int(FORGE_CHANNEL_ID),
        "channel_name": ch_name,
        "parent_channel_name": "forge",
        "mode": "forge",
        "conv_id": effective_conv_id,
        "model": model,
        "role": role,
        "elapsed_s": float(elapsed_s),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "thinking_tokens": thinking_tokens,
        "total_tokens": total_tokens,
    }


def update_chunk_and_build_tokens(
    build_id: str,
    chunk_id: str,
    token_dict: dict,
    db_path: Path | str = FORGE_DB_PATH,
) -> None:
    """Store cumulative token statistics in chunk and build metadata."""
    if not token_dict or not isinstance(token_dict, dict):
        return
    tot_tok = int(token_dict.get("total_tokens") or 0)
    in_tok = int(token_dict.get("input_tokens") or 0)
    out_tok = int(token_dict.get("output_tokens") or 0)
    cache_tok = int(token_dict.get("cache_read_tokens") or 0)
    think_tok = int(token_dict.get("thinking_tokens") or 0)

    try:
        with get_db_connection(db_path) as conn:
            # 1. Update chunk tokens
            chunk_row = conn.execute(
                "SELECT tokens_json, total_tokens FROM forge_chunks WHERE id = ?", (chunk_id,)
            ).fetchone()
            if chunk_row:
                curr_c_tokens = {}
                try:
                    curr_c_tokens = json.loads(chunk_row["tokens_json"] or "{}")
                except Exception:
                    curr_c_tokens = {}
                c_in = curr_c_tokens.get("input_tokens", 0) + in_tok
                c_out = curr_c_tokens.get("output_tokens", 0) + out_tok
                c_cache = curr_c_tokens.get("cache_read_tokens", 0) + cache_tok
                c_think = curr_c_tokens.get("thinking_tokens", 0) + think_tok
                c_tot = curr_c_tokens.get("total_tokens", 0) + tot_tok
                history = list(curr_c_tokens.get("history") or [])
                history.append({
                    "timestamp": time.time(),
                    "role": token_dict.get("role", "worker"),
                    "model": token_dict.get("model", ""),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_tokens": cache_tok,
                    "thinking_tokens": think_tok,
                    "total_tokens": tot_tok,
                    "elapsed_s": float(token_dict.get("elapsed_s") or 0.0),
                })
                updated_c_tokens = {
                    "input_tokens": c_in,
                    "output_tokens": c_out,
                    "cache_read_tokens": c_cache,
                    "thinking_tokens": c_think,
                    "total_tokens": c_tot,
                    "history": history,
                }
                conn.execute(
                    "UPDATE forge_chunks SET tokens_json = ?, total_tokens = ? WHERE id = ?",
                    (json.dumps(updated_c_tokens), c_tot, chunk_id),
                )

            # 2. Update build tokens
            build_row = conn.execute(
                "SELECT tokens_json, total_tokens FROM forge_builds WHERE id = ?", (build_id,)
            ).fetchone()
            if build_row:
                curr_b_tokens = {}
                try:
                    curr_b_tokens = json.loads(build_row["tokens_json"] or "{}")
                except Exception:
                    curr_b_tokens = {}
                b_in = curr_b_tokens.get("input_tokens", 0) + in_tok
                b_out = curr_b_tokens.get("output_tokens", 0) + out_tok
                b_cache = curr_b_tokens.get("cache_read_tokens", 0) + cache_tok
                b_think = curr_b_tokens.get("thinking_tokens", 0) + think_tok
                b_tot = curr_b_tokens.get("total_tokens", 0) + tot_tok
                updated_b_tokens = {
                    "input_tokens": b_in,
                    "output_tokens": b_out,
                    "cache_read_tokens": b_cache,
                    "thinking_tokens": b_think,
                    "total_tokens": b_tot,
                }
                conn.execute(
                    "UPDATE forge_builds SET tokens_json = ?, total_tokens = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(updated_b_tokens), b_tot, time.time(), build_id),
                )
    except Exception as e:
        print(f"[FORGE] Warning: failed updating chunk/build token metadata: {e}", file=sys.stderr)


_JOB_TITLE_ACRONYMS: frozenset[str] = frozenset({
    "API",
    "CLI",
    "CPU",
    "CSS",
    "DB",
    "DNS",
    "FORGE",
    "GPU",
    "HA",
    "HTML",
    "HTTP",
    "HTTPS",
    "ID",
    "IP",
    "JSON",
    "LAN",
    "LLM",
    "MCP",
    "NAS",
    "OTA",
    "PC",
    "PR",
    "RAM",
    "RCS",
    "SMS",
    "SQL",
    "SSH",
    "SSL",
    "TLS",
    "UI",
    "UPS",
    "URL",
    "VLAN",
    "VPN",
})
_JOB_VERSION_TOKEN_RE = re.compile(r"^v\d+(?:\.\d+)*$", re.IGNORECASE)


def _is_vault_origin(channel_val: Any) -> bool:
    """Return True if `channel_val` identifies the private #vault channel."""
    if channel_val is None or isinstance(channel_val, bool):
        return False
    if isinstance(channel_val, int):
        return channel_val == VAULT_CHANNEL_ID
    s = str(channel_val).strip().lower()
    if not s:
        return False
    if s.startswith("<#") and s.endswith(">"):
        s = s[2:-1].strip()
    s = s.lstrip("#").strip()
    return s in ("vault", str(VAULT_CHANNEL_ID))


def _is_vault_job(meta: Any) -> bool:
    """Return True if a detached job record (`dict`, `Mapping`, or `sqlite3.Row`) originates from #vault."""
    if meta is None:
        return False
    if isinstance(meta, Mapping):
        return _is_vault_origin(meta.get("channel")) or _is_vault_origin(meta.get("channel_id"))
    if isinstance(meta, sqlite3.Row) or hasattr(meta, "keys"):
        try:
            keys = set(meta.keys())
        except Exception:
            return False
        ch_val = meta["channel"] if "channel" in keys else None
        cid_val = meta["channel_id"] if "channel_id" in keys else None
        return _is_vault_origin(ch_val) or _is_vault_origin(cid_val)
    return False


def _humanize_job_name(raw_name: Any) -> str:
    """Convert raw hyphenated/underscored CLI slugs into readable titles while preserving existing human titles."""
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        return cleaned
    if "-" not in cleaned and "_" not in cleaned:
        return cleaned
    parts = [p for p in re.split(r"[-_]+", cleaned) if p]
    if not parts:
        return ""
    formatted: list[str] = []
    for tok in parts:
        upper_tok = tok.upper()
        if upper_tok in _JOB_TITLE_ACRONYMS:
            formatted.append(upper_tok)
        elif _JOB_VERSION_TOKEN_RE.fullmatch(tok):
            formatted.append(tok.lower())
        else:
            formatted.append(tok.capitalize())
    return " ".join(formatted)


def _format_channel_mention(channel_val: Any) -> str:
    """Format origin Discord channel as a clickable mention or readable label."""
    s = str(channel_val or "").strip()
    if s.startswith("<#") and s.endswith(">"):
        inner = s[2:-1].strip()
        if inner.isdigit():
            return f"<#{inner}>"
    raw = s.lstrip("#").strip().lower()
    if not raw:
        return f"<#{ZERO_CHAT_CHANNEL_ID}>"
    if raw.isdigit():
        return f"<#{raw}>"
    if raw == "baseball":
        return f"<#{BASEBALL_CHANNEL_ID}>"
    if raw == "zero-chat":
        return f"<#{ZERO_CHAT_CHANNEL_ID}>"
    if raw == "zero-ops":
        return f"<#{ZERO_OPS_CHANNEL_ID}>"
    if raw == "vault":
        return f"<#{VAULT_CHANNEL_ID}>"
    try:
        from tools.outbox import KNOWN_CHANNELS
    except Exception:
        try:
            from outbox import KNOWN_CHANNELS
        except Exception:
            KNOWN_CHANNELS = {}
    ch_id = KNOWN_CHANNELS.get(raw)
    if ch_id is not None:
        return f"<#{ch_id}>"
    return f"#{s.lstrip('#').strip()}"


def _extract_concise_error_line(raw_error: str) -> str:
    """Extract the most informative error line from raw error output, skipping trailing git hint: lines."""
    raw = str(raw_error or "").strip()
    if not raw:
        return ""
    candidates: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.fullmatch(r"[-=_*~]{2,}", stripped):
            continue
        if re.match(r"^(?:remote:\s*)?hint:", stripped, re.IGNORECASE):
            continue
        candidates.append(stripped)
    if not candidates:
        return ""

    priority_patterns = (
        re.compile(r"!\s*\[rejected\]", re.IGNORECASE),
        re.compile(r"\bAssertionError\b|Exception:|\bFAILED\b"),
        re.compile(r"\bfatal:", re.IGNORECASE),
        re.compile(r"\berror:", re.IGNORECASE),
    )
    for pat in priority_patterns:
        for cand in reversed(candidates):
            if pat.search(cand):
                return cand
    return candidates[-1]


def render_build_widget_embed(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Render a compact native Discord Embed dict for a FORGE build in #forge."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return {"title": f"⚠️ Build {build_id} not found", "color": 0xEF4444}
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()

    status_meta = {
        "queued": ("⏳", "QUEUED", 0xF59E0B),
        "running": ("🔨", "RUNNING", 0xA855F7),
        "awaiting_approval": ("🛑", "AWAITING APPROVAL", 0xF59E0B),
        "completed": ("✅", "COMPLETED", 0x10B981),
        "failed": ("❌", "FAILED", 0xEF4444),
        "cancelled": ("⚠️", "CANCELLED", 0x6B7280),
    }
    chunk_badge_map = {
        "pending": "⏳",
        "running": "🔨",
        "verifying": "🧪",
        "awaiting_approval": "👀",
        "merged": "✅",
        "failed": "❌",
    }

    b_status = str(build["status"] or "").strip().lower()
    b_emoji, b_label, color = status_meta.get(b_status, ("⚙️", b_status.upper(), 0x3B82F6))
    origin_ref = f"<#{build['origin_thread_id'] or build['origin_channel_id']}>"
    repo_name = Path(build["repo"]).name or "Zero-Agent"
    if repo_name == "workspace":
        is_ivy_origin = int(build["origin_channel_id"]) == BASEBALL_CHANNEL_ID or os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(BASEBALL_CHANNEL_ID)
        repo_name = "Ivy-Agent" if is_ivy_origin else "Zero-Agent"

    total = len(chunks)
    merged_count = sum(1 for c in chunks if str(c["status"] or "").strip().lower() == "merged")
    build_dur_suffix = ""
    if b_status in ("completed", "failed", "cancelled"):
        chunk_starts = [float(c["started_at"]) for c in chunks if c["started_at"] is not None]
        chunk_ends = [float(c["completed_at"]) for c in chunks if c["completed_at"] is not None]
        if chunk_starts and chunk_ends and max(chunk_ends) >= min(chunk_starts):
            build_dur_s = max(0.0, max(chunk_ends) - min(chunk_starts))
        elif build["created_at"] is not None and build["updated_at"] is not None:
            build_dur_s = max(0.0, float(build["updated_at"]) - float(build["created_at"]))
        else:
            build_dur_s = None
        if build_dur_s is not None:
            build_dur_suffix = f" · ⏱️ {_format_duration(build_dur_s)}"

    single_chunk_pr_suffix = ""
    single_chunk_diff_suffix = ""
    if total == 1:
        c0 = chunks[0]
        if c0["pr_number"]:
            single_chunk_pr_suffix = f" · PR #{c0['pr_number']}"
        c0_diff = _compact_diff_stat(c0["diff_stat"])
        if c0_diff:
            single_chunk_diff_suffix = f" · `{c0_diff}`"

    header_line = (
        f"**{b_label}** · `{repo_name}` · {origin_ref} · **{merged_count}/{total}** chunks"
        f"{single_chunk_pr_suffix}{single_chunk_diff_suffix}{build_dur_suffix}"
    )

    display_chunks = list(chunks)
    chunk_lines: list[str] = []
    if len(display_chunks) > 8:
        merged_indices = [i for i, c in enumerate(display_chunks) if str(c["status"] or "").strip().lower() == "merged"]
        if len(merged_indices) > 3:
            hidden_count = len(merged_indices) - 2
            chunk_lines.append(f"✅ *+{hidden_count} earlier chunk(s) merged*")
            keep_set = set(merged_indices[-2:]) | {i for i, c in enumerate(display_chunks) if str(c["status"] or "").strip().lower() != "merged"}
            display_chunks = [c for i, c in enumerate(display_chunks) if i in keep_set]

    for c in display_chunks:
        c_status = str(c["status"] or "").strip().lower()
        c_emoji = chunk_badge_map.get(c_status, "•")
        idx_num = c["chunk_index"] + 1
        pr_suffix = f" (PR #{c['pr_number']})" if c["pr_number"] else ""
        compact_diff = _compact_diff_stat(c["diff_stat"])
        diff_suffix = f" (`{compact_diff}`)" if compact_diff else ""
        chunk_dur_suffix = ""
        if c_status in ("merged", "completed", "failed") and c["started_at"] is not None and c["completed_at"] is not None:
            c_dur_s = max(0.0, float(c["completed_at"]) - float(c["started_at"]))
            chunk_dur_suffix = f" · ⏱️ {_format_duration(c_dur_s)}"
        if total > 1:
            chunk_lines.append(f"{c_emoji} **{idx_num}.** {c['title']}{pr_suffix}{diff_suffix}{chunk_dur_suffix}")
        if c_status in ("running", "verifying"):
            live_st = (c["live_status"] if "live_status" in c.keys() and c["live_status"] else "").strip()
            elapsed_prefix = ""
            if c["started_at"]:
                elapsed_s = max(0, int(time.time() - float(c["started_at"])))
                elapsed_prefix = f"({_format_duration(elapsed_s)}) · "
            if c_status == "verifying" and not live_st.startswith("Running Maker-Checker"):
                v_cmd_short = (c["verification_cmd"] or "auto-baseline").strip()[:50]
                chunk_lines.append(f"  ↳ 🧪 {elapsed_prefix}Running Maker-Checker gate (`{v_cmd_short}`)...")
            elif live_st:
                chunk_lines.append(f"  ↳ ⚡ {elapsed_prefix}{live_st[:130]}")
        elif c_status == "failed" and c["last_error"]:
            err_snip = _extract_concise_error_line(c["last_error"])[:110]
            if err_snip:
                chunk_lines.append(f"  ⚠️ `{err_snip}`")

    desc = header_line + ("\n\n" + "\n".join(chunk_lines) if chunk_lines else "")
    footer_suffix = " · Auto-clears in 1h" if b_status in ("completed", "failed", "cancelled") else ""
    return {
        "title": f"{b_emoji} {build['title'][:220]}",
        "description": desc[:4000],
        "color": color,
        "footer": {
            "text": f"Updated {_now_pt_str(build['updated_at'])}{footer_suffix}"
        },
    }


def render_build_widget_text(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> str:
    """Render the CLI/text summary for a FORGE build."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return f"⚠️ Build `{build_id}` not found."
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()

    embed = render_build_widget_embed(build_id, db_path=db_path)
    total = len(chunks)
    merged_count = sum(1 for c in chunks if str(c["status"] or "").strip().lower() == "merged")
    models = sorted({c["worker_model"] for c in chunks if c["worker_model"]})
    obj_line = f"\n- **Objective:** {build['objective'].strip()}" if build["objective"] else ""
    desc_lines = embed["description"].splitlines()
    extra_lines = desc_lines[2:]
    body_block = ("\n\n" + "\n".join(extra_lines)) if extra_lines else ""
    return (
        f"### {embed['title']} (`{build['id']}`)\n"
        f"- {desc_lines[0]} | `{', '.join(models)}`\n"
        f"- **Progress:** {merged_count}/{total} chunk(s) merged{obj_line}"
        f"{body_block}"
        f"\n\n*{embed['footer']['text']}*"
    )


def _v2_truncate_text(text: Any, max_len: int) -> str:
    """Collapse internal whitespace and truncate cleanly with an ellipsis."""
    cleaned = " ".join(str(text or "").split())
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return "…"
    return cleaned[: max_len - 1].rstrip() + "…"


def _v2_normalize_http_url(url: Any) -> Optional[str]:
    """Return a stripped http(s) URL string if valid, otherwise None."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned
    return None


def _v2_separator() -> dict:
    """Return a Components V2 small divider Separator component."""
    return {"type": 14, "divider": True, "spacing": 1}


def _v2_text(content: str) -> dict:
    """Return a Components V2 TextDisplay component."""
    return {"type": 10, "content": content}


def _v2_header_component(header_text: str, avatar_url: Optional[str]) -> dict:
    """Return a Components V2 Section with Thumbnail when `avatar_url` is valid, else a TextDisplay."""
    valid_avatar_url = _v2_normalize_http_url(avatar_url)
    if valid_avatar_url is not None:
        return {
            "type": 9,
            "components": [_v2_text(header_text)],
            "accessory": {"type": 11, "media": {"url": valid_avatar_url}},
        }
    return _v2_text(header_text)


def _count_v2_components(items: list[dict]) -> int:
    """Recursively count total Components V2 items including nested Section children and accessories."""
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        total += 1
        nested = item.get("components")
        if isinstance(nested, list):
            total += _count_v2_components(nested)
        accessory = item.get("accessory")
        if isinstance(accessory, dict):
            total += _count_v2_components([accessory])
    return total


def _total_v2_text_chars(items: list[dict]) -> int:
    """Recursively sum all text characters across Components V2 TextDisplay components."""
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            total += len(content)
        nested = item.get("components")
        if isinstance(nested, list):
            total += _total_v2_text_chars(nested)
        accessory = item.get("accessory")
        if isinstance(accessory, dict):
            total += _total_v2_text_chars([accessory])
    return total


def _wrap_v2_container(children: list[dict], accent_color: int) -> dict:
    """Wrap `children` in a Components V2 Container payload capped at <= 40 total components."""
    trimmed = list(children)
    container = {"type": 17, "accent_color": int(accent_color), "components": trimmed}
    if _count_v2_components([container]) > FORGE_V2_MAX_COMPONENTS and len(trimmed) > 4:
        # Preserve header (index 0), top separator (index 1), bottom separator (-2), footer (-1)
        head = trimmed[:2]
        tail = trimmed[-2:]
        body = [c for c in trimmed[2:-2] if c.get("type") != 14]
        trimmed = head + body + tail
        container["components"] = trimmed
        while _count_v2_components([container]) > FORGE_V2_MAX_COMPONENTS and len(body) > 1:
            body.pop()
            container["components"] = head + body + tail
    return {"flags": DISCORD_IS_COMPONENTS_V2_FLAG, "components": [container]}


def render_build_widget_v2_payload(
    build_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    *,
    avatar_url: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """Render a Discord Components V2 Container checklist card payload for a FORGE build in #forge."""
    ts = float(now) if now is not None else time.time()
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return _wrap_v2_container(
                [
                    _v2_header_component(f"### ⚠️ Build {build_id} not found", avatar_url),
                    _v2_separator(),
                    _v2_text("-# No build record found in FORGE database."),
                ],
                FORGE_V2_COLOR_FAILED,
            )
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()

    b_status = str(build["status"] or "").strip().lower()
    total = len(chunks)
    merged_count = sum(1 for c in chunks if str(c["status"] or "").strip().lower() == "merged")

    if b_status == "completed":
        if total > 0 and merged_count == total:
            state_label, accent_color = "Completed", FORGE_V2_COLOR_COMPLETED
        else:
            state_label, accent_color = "Partially Completed", FORGE_V2_COLOR_WARNING
    else:
        build_state_map = {
            "queued": ("Queued", FORGE_V2_COLOR_WARNING),
            "running": ("Running", FORGE_V2_COLOR_RUNNING),
            "awaiting_approval": ("Awaiting Approval", FORGE_V2_COLOR_WARNING),
            "failed": ("Failed", FORGE_V2_COLOR_FAILED),
            "cancelled": ("Cancelled", FORGE_V2_COLOR_CANCELLED),
        }
        state_label, accent_color = build_state_map.get(
            b_status,
            (b_status.replace("_", " ").title() or "Running", FORGE_V2_COLOR_RUNNING),
        )

    origin_ref = f"<#{build['origin_thread_id'] or build['origin_channel_id']}>"
    repo_name = Path(build["repo"]).name or "Zero-Agent"
    if repo_name == "workspace":
        is_ivy_origin = (
            int(build["origin_channel_id"]) == BASEBALL_CHANNEL_ID
            or os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(BASEBALL_CHANNEL_ID)
        )
        repo_name = "Ivy-Agent" if is_ivy_origin else "Zero-Agent"
    repo_name = repo_name.replace("`", "")

    # Cap visible chunks to 8, summarizing earlier merged chunks when >8
    hidden_merged_count = 0
    tail_overflow = 0
    if total <= FORGE_V2_MAX_VISIBLE_CHUNKS:
        visible_chunks = list(chunks)
    else:
        merged_indices = [i for i, c in enumerate(chunks) if str(c["status"] or "").strip().lower() == "merged"]
        non_merged_indices = [i for i, c in enumerate(chunks) if str(c["status"] or "").strip().lower() != "merged"]
        if len(non_merged_indices) >= FORGE_V2_MAX_VISIBLE_CHUNKS:
            hidden_merged_count = len(merged_indices)
            visible_chunks = [chunks[i] for i in non_merged_indices[:FORGE_V2_MAX_VISIBLE_CHUNKS]]
            tail_overflow = len(non_merged_indices) - FORGE_V2_MAX_VISIBLE_CHUNKS
        else:
            keep_merged_n = min(len(merged_indices), FORGE_V2_MAX_VISIBLE_CHUNKS - len(non_merged_indices))
            kept_merged = merged_indices[-keep_merged_n:] if keep_merged_n > 0 else []
            hidden_merged_count = len(merged_indices) - len(kept_merged)
            keep_set = set(non_merged_indices) | set(kept_merged)
            visible_chunks = [c for i, c in enumerate(chunks) if i in keep_set]

    start_epoch = int(float(build["created_at"]) if build["created_at"] is not None else ts)
    build_dur_s = 0.0
    if b_status in TERMINAL_BUILD_STATUSES:
        chunk_starts = [float(c["started_at"]) for c in chunks if c["started_at"] is not None]
        chunk_ends = [float(c["completed_at"]) for c in chunks if c["completed_at"] is not None]
        if chunk_starts and chunk_ends and max(chunk_ends) >= min(chunk_starts):
            build_dur_s = max(0.0, max(chunk_ends) - min(chunk_starts))
        elif build["created_at"] is not None and build["updated_at"] is not None:
            build_dur_s = max(0.0, float(build["updated_at"]) - float(build["created_at"]))
        else:
            build_dur_s = max(0.0, ts - float(start_epoch))
        finish_epoch = (
            int(max(chunk_ends))
            if chunk_ends
            else (int(float(build["updated_at"])) if build["updated_at"] is not None else int(ts))
        )
        footer_text = f"-# {origin_ref} · {repo_name} · Done <t:{finish_epoch}:t> · Clears in 1h"
    else:
        footer_text = f"-# {origin_ref} · {repo_name} · Started <t:{start_epoch}:t>"

    def _assemble_payload(title_max: int, chunk_max: int, live_max: int, err_max: int) -> dict:
        safe_title = _v2_truncate_text(build["title"] or f"Build {build_id}", title_max)
        count_part = f" · {merged_count}/{total}" if total > 1 else ""
        dur_part = f" · {_format_duration(build_dur_s)}" if b_status in TERMINAL_BUILD_STATUSES else ""
        header_text = f"### {safe_title}\n-# {state_label}{count_part}{dur_part}"
        children: list[dict] = [
            _v2_header_component(header_text, avatar_url),
            _v2_separator(),
        ]

        if not visible_chunks:
            children.append(_v2_text("-# Waiting for chunks..."))
        else:
            if hidden_merged_count > 0:
                chunk_word = "chunk" if hidden_merged_count == 1 else "chunks"
                children.append(_v2_text(f"-# ✅ +{hidden_merged_count} earlier {chunk_word} merged"))

            for c in visible_chunks:
                c_status = str(c["status"] or "").strip().lower()
                idx_num = int(c["chunk_index"]) + 1
                c_title = _v2_truncate_text(c["title"] or f"Chunk {idx_num}", chunk_max)

                if c["started_at"] is not None and c["completed_at"] is not None:
                    c_dur_str = _format_duration(max(0.0, float(c["completed_at"]) - float(c["started_at"])))
                else:
                    c_dur_str = "0s"

                if c_status in ("merged", "completed"):
                    pr_suffix = f" · PR #{c['pr_number']}" if c["pr_number"] else ""
                    compact_diff = _compact_diff_stat(c["diff_stat"]).replace("`", "")
                    diff_suffix = f" · {compact_diff}" if compact_diff else ""
                    step_line = f"✅ {idx_num}. {c_title}\n-# {c_dur_str}{pr_suffix}{diff_suffix}"
                elif c_status in ("running", "verifying"):
                    started_epoch = int(float(c["started_at"]) if c["started_at"] is not None else ts)
                    verb = "verifying" if c_status == "verifying" else "started"
                    live_st = (c["live_status"] if "live_status" in c.keys() and c["live_status"] else "").strip()
                    if c_status == "verifying" and not live_st.startswith("Running Maker-Checker"):
                        v_cmd_short = _v2_truncate_text((c["verification_cmd"] or "auto-baseline").replace("`", ""), 50)
                        step_detail = f"-# 🧪 Running Maker-Checker gate ({v_cmd_short}) · <t:{started_epoch}:R>"
                    elif live_st:
                        step_detail = f"-# ⚡ {_v2_truncate_text(live_st, live_max)} · <t:{started_epoch}:R>"
                    else:
                        step_detail = f"-# {verb} <t:{started_epoch}:R>"
                    step_line = f"🔄 **{idx_num}. {c_title}**\n{step_detail}"
                elif c_status == "failed":
                    step_line = f"❌ **{idx_num}. {c_title}** · *{c_dur_str}*"
                    if c["last_error"]:
                        err_line = _extract_concise_error_line(c["last_error"])
                        if err_line:
                            err_snip = _v2_truncate_text(err_line.replace("`", ""), err_max)
                            step_line += f"\n-# ⚠️ {err_snip}"
                else:
                    step_line = f"-# ○ {idx_num}. {c_title}"

                children.append(_v2_text(step_line))

            if tail_overflow > 0:
                chunk_word = "chunk" if tail_overflow == 1 else "chunks"
                children.append(_v2_text(f"-# … and {tail_overflow} more {chunk_word}"))

        children.append(_v2_separator())
        children.append(_v2_text(footer_text))
        return _wrap_v2_container(children, accent_color)

    for limits in (
        (120, 140, 130, 110),
        (90, 90, 90, 80),
        (60, 55, 60, 55),
    ):
        payload = _assemble_payload(*limits)
        if _total_v2_text_chars(payload["components"]) <= FORGE_V2_MAX_CONTENT_CHARS:
            return payload
    return _assemble_payload(40, 35, 40, 40)


def post_or_update_build_widget(
    build_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> Optional[int]:
    """Post or edit the live Components V2 checklist card (falling back to legacy embed on HTTP 400) for `build_id` inside #forge."""
    token = _get_discord_token(for_forge_channel=True)
    wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
    if not token and not wh:
        return None

    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT title, forge_message_id, plan_json, origin_channel_id FROM forge_builds WHERE id = ?",
            (build_id,),
        ).fetchone()
        if not row:
            return None
        msg_id = row["forge_message_id"]

    build_preview = _build_forge_card_push_preview("FORGE Build", row["title"] or build_id)

    spec_author = _resolve_build_spec_author(row)
    avatar_url = _resolve_agent_avatar_url(
        spec_author,
        token,
        db_path=db_path,
        forge_channel_id=forge_channel_id,
    )
    payload = render_build_widget_v2_payload(build_id, db_path=db_path, avatar_url=avatar_url)

    def _patch_with_legacy_fallback(target_msg_id: int) -> tuple[bool, int]:
        ok_patch, status_code = _patch_forge_channel_message(
            int(target_msg_id),
            payload=payload,
            forge_channel_id=forge_channel_id,
            token=token,
            db_path=db_path,
        )
        if ok_patch or status_code != 400:
            return ok_patch, status_code
        legacy_payload = {"content": "", "embeds": [render_build_widget_embed(build_id, db_path=db_path)]}
        return _patch_forge_channel_message(
            int(target_msg_id),
            payload=legacy_payload,
            forge_channel_id=forge_channel_id,
            token=token,
            db_path=db_path,
        )

    try:
        if msg_id is not None and int(msg_id) > 0:
            ok_patch, status_code = _patch_with_legacy_fallback(int(msg_id))
            if ok_patch:
                return int(msg_id)
            if status_code != 404:
                return None
            with get_db_connection(db_path) as conn:
                conn.execute(
                    "UPDATE forge_builds SET forge_message_id = NULL, updated_at = ? WHERE id = ? AND forge_message_id = ?",
                    (time.time(), build_id, int(msg_id)),
                )

        now = time.time()
        stale_cutoff = now - _WIDGET_CLAIM_TTL_SECONDS
        claimed = False
        existing_id: Optional[int] = None
        with get_db_connection(db_path) as conn:
            cur = conn.execute(
                """
                UPDATE forge_builds
                SET forge_message_id = ?, updated_at = ?
                WHERE id = ?
                  AND (
                      forge_message_id IS NULL
                      OR forge_message_id = 0
                      OR (forge_message_id = ? AND updated_at < ?)
                  )
                """,
                (_WIDGET_CLAIM_SENTINEL, now, build_id, _WIDGET_CLAIM_SENTINEL, stale_cutoff),
            )
            claimed = cur.rowcount > 0
            if not claimed:
                re_row = conn.execute(
                    "SELECT forge_message_id FROM forge_builds WHERE id = ?",
                    (build_id,),
                ).fetchone()
                if re_row is None:
                    return None
                existing_id = re_row["forge_message_id"]

        if not claimed:
            if existing_id is not None and int(existing_id) > 0:
                ok_patch, _ = _patch_with_legacy_fallback(int(existing_id))
                return int(existing_id) if ok_patch else None
            return None

        posted_ok = False
        try:
            new_msg_id = _post_forge_channel_message(
                payload=payload,
                forge_channel_id=forge_channel_id,
                token=token,
                db_path=db_path,
                preview_text=build_preview,
            )
            if new_msg_id is not None and int(new_msg_id) > 0:
                final_msg_id = int(new_msg_id)
                with get_db_connection(db_path) as conn:
                    conn.execute(
                        "UPDATE forge_builds SET forge_message_id = ?, updated_at = ? WHERE id = ?",
                        (final_msg_id, time.time(), build_id),
                    )
                posted_ok = True
                return final_msg_id
        finally:
            if not posted_ok:
                try:
                    with get_db_connection(db_path) as conn:
                        conn.execute(
                            "UPDATE forge_builds SET forge_message_id = NULL, updated_at = ? WHERE id = ? AND forge_message_id = ?",
                            (time.time(), build_id, _WIDGET_CLAIM_SENTINEL),
                        )
                except Exception as release_err:
                    print(f"[FORGE] Warning releasing #forge widget claim for {build_id}: {release_err}")
    except Exception as e:
        print(f"[FORGE] Warning updating #forge widget for {build_id}: {e}")
    return None


def render_job_widget_embed(task_id: str, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Render a compact native Discord Embed dict for a detached background job in #forge."""
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta:
        return {"title": f"⚠️ Job {task_id} not found", "color": 0xEF4444}

    status = str(meta.get("status") or "starting").strip().lower()
    status_meta = {
        "starting": ("⏳", "STARTING", 0xF59E0B),
        "running": ("⚙️", "RUNNING", 0x3B82F6),
        "completed": ("✅", "COMPLETED", 0x10B981),
        "failed": ("❌", "FAILED", 0xEF4444),
        "timed_out": ("⏱️", "TIMED OUT", 0xEF4444),
        "cancelled": ("🛑", "CANCELLED", 0x6B7280),
        "unknown_exit": ("⚠️", "INTERRUPTED", 0xEF4444),
    }
    b_emoji, b_label, color = status_meta.get(status, ("⚙️", status.upper(), 0x3B82F6))

    origin_ref = _format_channel_mention(meta.get("channel", "zero-chat"))
    cwd = meta.get("cwd", "/workspace")
    repo_name = Path(cwd).name or "Zero-Agent"
    if repo_name == "workspace":
        raw_ch = str(meta.get("channel", "")).strip().lstrip("#")
        is_ivy_origin = raw_ch in ("baseball", str(BASEBALL_CHANNEL_ID)) or os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(BASEBALL_CHANNEL_ID)
        repo_name = "Ivy-Agent" if is_ivy_origin else "Zero-Agent"

    dur_val = meta.get("duration_seconds")
    if dur_val is not None:
        dur_str = _format_duration(dur_val)
    elif meta.get("end_time") and meta.get("start_time"):
        dur_str = _format_duration(max(0.0, float(meta["end_time"]) - float(meta["start_time"])))
    elif meta.get("start_time"):
        dur_str = _format_duration(time.time() - float(meta["start_time"]))
    else:
        dur_str = "0s"

    header_line = f"**{b_label}** · `{repo_name}` · {origin_ref} · ⏱️ {dur_str}"

    command = meta.get("command", "").strip()
    cmd_snippet = command[:180] + ("..." if len(command) > 180 else "")
    cmd_line = f"**Command:** `{cmd_snippet}`" if cmd_snippet else ""

    # Tail up to 4 non-banner lines from log_file, bounding per-line & total output length
    tail_lines = _extract_job_log_tail(meta.get("log_file"), max_lines=4)

    desc_parts = [header_line]
    if cmd_line:
        desc_parts.append(cmd_line)
    if tail_lines:
        recent_out = "\n".join(tail_lines)
        if len(recent_out) > 280:
            recent_out = recent_out[:277] + "..."
        desc_parts.append("**Recent Output:**\n```text\n" + recent_out + "\n```")
    elif status in ("starting", "running"):
        desc_parts.append("*Initializing process output...*")

    desc = "\n\n".join(desc_parts)

    footer_time = meta.get("end_time") or meta.get("start_time") or time.time()
    footer_suffix = " · Auto-clears in 1h" if status in TERMINAL_JOB_STATUSES else ""
    display_name = _humanize_job_name(meta.get("name")) or "Background Task"
    return {
        "title": f"{b_emoji} {display_name[:220]}",
        "description": desc[:4000],
        "color": color,
        "footer": {
            "text": f"{_now_pt_str(footer_time)}{footer_suffix}"
        },
    }


_LOG_TS_PREFIX_RE = re.compile(
    r"^(?:\[\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*"
    r"|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*(?:[-|]\s*)?"
    r"|\[\d{2}:\d{2}:\d{2}\]\s*)"
)
_LOG_LEVEL_PREFIX_RE = re.compile(r"^(?:\[INFO\]|INFO\s*[:\-])\s*", re.IGNORECASE)
_BARE_BRACE_RE = re.compile(r'^[\[\]{},;:"\'\s]+$')
_JSON_NULL_FRAG_RE = re.compile(r'^"[^"]+"\s*:\s*(?:null|false|\[\]|\{\}|""),?$', re.IGNORECASE)
_KEY_NULL_FRAG_RE = re.compile(r"^[A-Za-z0-9_.\-]+\s*:\s*(?:null|None)\s*,?$", re.IGNORECASE)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BOX_DRAWING_PREFIX_RE = re.compile(r"^[\s\u2500-\u257f]+")

_RAW_COLLECTION_LITERALS = ("[(", "[{", "('", '("', "{'", '{"', "['", '["')
_RAW_LEADING_COLLECTION_OPENERS = (*_RAW_COLLECTION_LITERALS, "[[", "((")
_RAW_COLON_BRACKET_RE = re.compile(r":\s*[\[\{](?:['\"{\[\(]|[^\]\}]*,)")
_RAW_COLON_PAREN_RE = re.compile(
    r":\s*\((?:['\"{\[\(]|(?:\s*(?:[-+]?\d+(?:\.\d+)?|True|False|None|null)\s*,)+\s*(?:[-+]?\d+(?:\.\d+)?|True|False|None|null)?\s*\))"
)
_RAW_EMPTY_COLLECTION_RE = re.compile(r":\s*(?:\[\]|\{\}|\(\))\s*$")
_RAW_QUOTED_KEY_FRAG_RE = re.compile(r"""^["'][^"']+["']\s*:""")
_RAW_DOTTED_KEY_DUMP_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z_][a-z0-9_]+)+\s*[:=]")
_RAW_OBJECT_REPR_RE = re.compile(r"<[^<>]+\s+object\s+at\s+0x[0-9a-fA-F]+>")
_RAW_TRACEBACK_FILE_RE = re.compile(r'^File\s+"[^"]+",\s+line\s+\d+')
_RAW_KV_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*=\S+")
_RAW_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_RAW_SECTION_DIVIDER_RE = re.compile(r"(?:[=\-_*~]{3,}|(={3,}|-{3,})\s*.*\1)")
_RAW_NUMERIC_LINE_RE = re.compile(r"[-+]?\d+(?:\.\d+)?(?:\s+[-+]?\d+(?:\.\d+)?)*")


def _is_runner_banner_line(line: str) -> bool:
    """Return True if `line` is empty or a Detached Runner header/footer banner."""
    s = line.strip()
    return (
        not s
        or s.startswith("--- [Detached Runner]")
        or s.startswith("[Detached Runner]")
        or s.startswith("--- Command:")
        or s.startswith("--- Target Channel:")
        or s.startswith("--- Exit Code:")
    )


def _is_raw_data_dump_line(line: str) -> bool:
    """Return True if `line` looks like raw serialized data, debug dumps, tracebacks, or dividers."""
    s = _ANSI_ESCAPE_RE.sub("", line).strip()
    if not s:
        return False

    if s.endswith(":"):
        return True

    if _RAW_SECTION_DIVIDER_RE.fullmatch(s) or _RAW_NUMERIC_LINE_RE.fullmatch(s):
        return True

    if s.startswith("Traceback (most recent call last):") or _RAW_TRACEBACK_FILE_RE.match(s):
        return True

    if _RAW_OBJECT_REPR_RE.search(s):
        return True

    if _RAW_DOTTED_KEY_DUMP_RE.match(s) or _RAW_QUOTED_KEY_FRAG_RE.match(s):
        return True

    if any(tok in s for tok in _RAW_COLLECTION_LITERALS):
        return True

    if _RAW_COLON_BRACKET_RE.search(s) or _RAW_COLON_PAREN_RE.search(s) or _RAW_EMPTY_COLLECTION_RE.search(s):
        return True

    if s.startswith(_RAW_LEADING_COLLECTION_OPENERS) or re.fullmatch(r"\(\s*\),?", s):
        return True

    if s.startswith("[") and re.search(r"\](?:,|\.\.\.)?\s*$", s) and not re.match(r"^\[[^\[\]]+\]\s+\S", s):
        if any(ch in s for ch in ("'", '"', ",", ":")):
            return True
    elif s.startswith("{") and re.search(r"\}(?:,|\.\.\.)?\s*$", s):
        if any(ch in s for ch in ("'", '"', ",", ":")):
            return True
    elif s.startswith("(") and re.search(r"\)(?:,|\.\.\.)?\s*$", s) and not re.match(r"^\([^()]+\)\s+\S", s):
        if any(ch in s for ch in ("'", '"', ",", ":")):
            return True

    if len(_RAW_KV_TOKEN_RE.findall(s)) >= 2 and _RAW_ISO_TS_RE.search(s):
        return True

    return False


def _extract_job_log_tail(log_file: Optional[str], max_lines: int = 5) -> list[str]:
    """Tail up to `max_lines` cleaned non-banner lines from a detached job log file."""
    tail_lines: list[str] = []
    if log_file:
        lp = Path(log_file)
        if lp.exists():
            try:
                with open(lp, "r", encoding="utf-8", errors="replace") as lf:
                    for line in lf:
                        cleaned = _ANSI_ESCAPE_RE.sub("", line)
                        cleaned = _BOX_DRAWING_PREFIX_RE.sub("", cleaned)
                        cleaned = " ".join(cleaned.split())
                        if not cleaned or _is_runner_banner_line(cleaned):
                            continue
                        if len(cleaned) > 90:
                            cleaned = cleaned[:87].rstrip() + "..."
                        tail_lines.append(cleaned)
            except Exception:
                pass
    limit = max(1, int(max_lines))
    return tail_lines[-limit:]


def _format_json_outcome_from_dict(data: dict[str, Any]) -> str:
    """Synthesize a concise 1-2 line summary from a trailing JSON object, skipping null/false/empty fields."""
    if not isinstance(data, dict) or not data:
        return ""

    def _is_meaningful(val: Any) -> bool:
        if val is None or val is False:
            return False
        if isinstance(val, str):
            return bool(val.strip())
        if isinstance(val, (list, dict)):
            return len(val) > 0
        return True

    def _get_nested(d: dict[str, Any], *keys: str) -> Any:
        cur: Any = d
        for k in keys:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(k)
        return cur

    theme_val = next(
        (
            str(v).strip()
            for v in (
                data.get("theme_title"),
                data.get("style_label"),
                data.get("theme"),
                data.get("title"),
            )
            if isinstance(v, str) and v.strip()
        ),
        "",
    )
    date_val = next(
        (
            str(v).strip()
            for v in (
                data.get("target_date"),
                data.get("date"),
            )
            if isinstance(v, str) and v.strip()
        ),
        "",
    )

    msg_val = ""
    for candidate in (
        data.get("summary"),
        data.get("result_summary"),
        _get_nested(data, "deploy", "message"),
        _get_nested(data, "result", "message"),
        data.get("message"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            msg_val = " ".join(candidate.strip().split())
            break

    status_val = data.get("status")
    status_str = str(status_val).strip() if isinstance(status_val, str) and status_val.strip() else ""

    metric_parts: list[str] = []
    deployed_val = data.get("deployed")
    if deployed_val is None:
        deployed_val = _get_nested(data, "deploy", "deployed")
    if deployed_val is True:
        metric_parts.append("deployed")

    seen_metric_keys: set[str] = set()
    for mk in ("count", "updated", "synced", "created", "passed", "processed", "total"):
        mv = data.get(mk)
        if mv is None:
            mv = _get_nested(data, "deploy", mk)
        if _is_meaningful(mv) and not isinstance(mv, (dict, list, bool)):
            if not (msg_val and str(mv) in msg_val):
                metric_parts.append(f"{mk}: {mv}")
                seen_metric_keys.add(mk)
    for k, v in data.items():
        if (
            k not in seen_metric_keys
            and (k.endswith("_count") or k == "files_changed")
            and isinstance(v, (int, float))
            and not isinstance(v, bool)
            and v > 0
        ):
            if not (msg_val and str(v) in msg_val):
                metric_parts.append(f"{k}: {v}")
                seen_metric_keys.add(k)

    lines: list[str] = []
    if theme_val:
        header_parts = [p for p in (theme_val, date_val) if p]
        lines.append(" · ".join(header_parts))
    elif date_val and msg_val:
        msg_val = f"{msg_val} · {date_val}"
    elif date_val:
        lines.append(date_val)

    if msg_val and msg_val not in lines:
        lines.append(msg_val)

    tail_parts: list[str] = []
    if status_str and (not lines and not metric_parts):
        tail_parts.append(f"status: {status_str}")
    elif status_str and status_str.lower() not in ("ok", "success", "completed"):
        tail_parts.append(status_str)
    tail_parts.extend(metric_parts)
    if msg_val and any(w in msg_val.lower() for w in ("deploy", "publish")):
        tail_parts = [p for p in tail_parts if p != "deployed"]

    if tail_parts:
        tail_line = " · ".join(tail_parts)
        if len(lines) < 2:
            lines.append(tail_line)
        else:
            lines[1] = f"{lines[1]} ({tail_line})"

    if not lines:
        scalar_parts: list[str] = []
        for k, v in data.items():
            if not _is_meaningful(v):
                continue
            if isinstance(v, dict):
                for sub_k, sub_v in v.items():
                    if _is_meaningful(sub_v) and not isinstance(sub_v, (dict, list)):
                        scalar_parts.append(f"{k}.{sub_k}: {sub_v}")
                        if len(scalar_parts) >= 3:
                            break
            elif not isinstance(v, list):
                scalar_parts.append(f"{k}: {v}")
            if len(scalar_parts) >= 3:
                break
        if scalar_parts:
            lines.append(" · ".join(scalar_parts))

    if not lines:
        return ""
    result = "\n".join(lines[:2])
    return result[:257].rstrip() + "..." if len(result) > 260 else result


def _extract_job_outcome_summary(meta: dict) -> str:
    """Extract a clean 1-2 line outcome summary for a completed detached job."""
    for key in ("summary", "result_summary"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            lines = [" ".join(ln.split()) for ln in val.strip().splitlines() if ln.strip()]
            text = "\n".join(lines)
            return text[:257].rstrip() + "..." if len(text) > 260 else text

    log_file = meta.get("log_file")
    if not log_file:
        return ""
    lp = Path(log_file)
    if not lp.exists() or not lp.is_file():
        return ""

    max_bytes = 32768
    try:
        with open(lp, "rb") as lf:
            lf.seek(0, os.SEEK_END)
            size = lf.tell()
            if size > max_bytes:
                lf.seek(-max_bytes, os.SEEK_END)
                raw_bytes = lf.read()
                nl_idx = raw_bytes.find(b"\n")
                if nl_idx != -1:
                    raw_bytes = raw_bytes[nl_idx + 1 :]
            else:
                lf.seek(0)
                raw_bytes = lf.read()
    except Exception:
        return ""

    text = _ANSI_ESCAPE_RE.sub("", raw_bytes.decode("utf-8", errors="replace"))
    content_lines = [ln.rstrip() for ln in text.splitlines() if not _is_runner_banner_line(ln)]
    if not content_lines:
        return ""

    joined = "\n".join(content_lines)
    if joined.rstrip().endswith("}"):
        brace_positions = [i for i, ch in enumerate(joined) if ch == "{"]
        for pos in reversed(brace_positions[-150:]):
            try:
                parsed = json.loads(joined[pos:])
            except Exception:
                continue
            if isinstance(parsed, dict):
                synthesized = _format_json_outcome_from_dict(parsed)
                if synthesized:
                    return synthesized
                break

    return ""


def render_job_widget_v2_payload(
    task_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    *,
    avatar_url: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """Render a Discord Components V2 Container checklist card payload for a detached background job in #forge."""
    ts = float(now) if now is not None else time.time()
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta:
        return _wrap_v2_container(
            [
                _v2_header_component(f"### ⚠️ Job {task_id} not found", avatar_url),
                _v2_separator(),
                _v2_text("-# No detached job metadata found."),
            ],
            FORGE_V2_COLOR_FAILED,
        )

    status = str(meta.get("status") or "starting").strip().lower()
    job_state_map = {
        "starting": ("Starting", FORGE_V2_COLOR_WARNING),
        "running": ("Running", FORGE_V2_COLOR_RUNNING),
        "completed": ("Completed", FORGE_V2_COLOR_COMPLETED),
        "failed": ("Failed", FORGE_V2_COLOR_FAILED),
        "timed_out": ("Timed Out", FORGE_V2_COLOR_FAILED),
        "cancelled": ("Cancelled", FORGE_V2_COLOR_CANCELLED),
        "unknown_exit": ("Interrupted", FORGE_V2_COLOR_FAILED),
    }
    state_label, accent_color = job_state_map.get(
        status,
        (status.replace("_", " ").title() or "Running", FORGE_V2_COLOR_RUNNING),
    )

    origin_ref = _format_channel_mention(meta.get("channel", "zero-chat"))
    cwd = meta.get("cwd", "/workspace")
    repo_name = Path(cwd).name or "Zero-Agent"
    if repo_name == "workspace":
        raw_ch = str(meta.get("channel", "")).strip().lstrip("#")
        is_ivy_origin = (
            raw_ch in ("baseball", str(BASEBALL_CHANNEL_ID))
            or os.getenv("DISCORD_CHANNEL_ID", "").strip() == str(BASEBALL_CHANNEL_ID)
        )
        repo_name = "Ivy-Agent" if is_ivy_origin else "Zero-Agent"
    repo_name = repo_name.replace("`", "")

    start_time = float(meta["start_time"]) if meta.get("start_time") else ts
    start_epoch = int(start_time)

    dur_val = meta.get("duration_seconds")
    if dur_val is not None:
        dur_str = _format_duration(max(0.0, float(dur_val)))
    elif meta.get("end_time") and meta.get("start_time"):
        dur_str = _format_duration(max(0.0, float(meta["end_time"]) - float(meta["start_time"])))
    elif meta.get("start_time"):
        dur_str = _format_duration(max(0.0, ts - float(meta["start_time"])))
    else:
        dur_str = "0s"

    summary_url = _v2_normalize_http_url(meta.get("summary_url")) or _v2_normalize_http_url(meta.get("result_url"))
    latest_line = ""
    if status == "completed":
        outcome_summary = _extract_job_outcome_summary(meta)
        if not outcome_summary:
            if meta.get("notify_on_success") or summary_url:
                outcome_summary = f"Finished cleanly. Summary posted in {origin_ref}."
            else:
                outcome_summary = "Finished cleanly."
        recent_out = ""
    else:
        outcome_summary = ""
        tail_lines = _extract_job_log_tail(meta.get("log_file"))
        for candidate in reversed(tail_lines):
            s = candidate.strip()
            if not s or _BARE_BRACE_RE.fullmatch(s) or _JSON_NULL_FRAG_RE.match(s) or _KEY_NULL_FRAG_RE.match(s):
                continue
            latest_line = s
            break
        recent_out = "\n".join(tail_lines)
        if len(recent_out) > 360:
            recent_out = recent_out[:357].rstrip() + "..."

    is_terminal = status in TERMINAL_JOB_STATUSES
    if is_terminal:
        finish_epoch = (
            int(float(meta["end_time"]))
            if meta.get("end_time")
            else (
                int(float(meta["start_time"]) + max(0.0, float(dur_val)))
                if (meta.get("start_time") and dur_val is not None)
                else int(ts)
            )
        )
        footer_text = f"-# {origin_ref} · {repo_name} · Done <t:{finish_epoch}:t> · Clears in 1h"
    else:
        footer_text = f"-# {origin_ref} · {repo_name} · Started <t:{start_epoch}:t>"

    raw_summary = meta.get("summary") or meta.get("description")

    def _assemble_payload(title_max: int, desc_max: int, summary_max: int, live_max: int, err_max: int) -> dict:
        display_name = _humanize_job_name(meta.get("name")) or "Background Task"
        safe_title = _v2_truncate_text(display_name, title_max)
        if is_terminal:
            subtitle = f"-# {state_label} · {dur_str}"
            if status == "completed" and summary_url:
                subtitle += f" · [View Summary](<{summary_url}>)"
        else:
            subtitle = f"-# {state_label}"
        header_text = f"### {safe_title}\n{subtitle}"

        if status == "completed":
            summary_body = outcome_summary
            if len(summary_body) > summary_max:
                summary_body = summary_body[: max(1, summary_max - 3)].rstrip() + "..."

            children: list[dict] = [
                _v2_header_component(header_text, avatar_url),
                _v2_separator(),
                _v2_text(f"✅ {summary_body}"),
                _v2_separator(),
                _v2_text(footer_text),
            ]
            return _wrap_v2_container(children, accent_color)

        if not is_terminal:
            short_summary = _v2_truncate_text(raw_summary, desc_max) if raw_summary else ""
            if short_summary:
                top_line = f"🔄 **{short_summary}**"
            elif status == "starting":
                top_line = "🔄 **Starting…**"
            elif status == "running":
                top_line = "🔄 **Running…**"
            else:
                top_line = f"🔄 **{state_label}…**"

            if latest_line:
                live_snip = _v2_truncate_text(latest_line.replace("`", ""), live_max)
                sub_line = f"-# ⚡ {live_snip} · <t:{start_epoch}:R>"
            else:
                sub_line = f"-# started <t:{start_epoch}:R>"

            children = [
                _v2_header_component(header_text, avatar_url),
                _v2_separator(),
                _v2_text(f"{top_line}\n{sub_line}"),
                _v2_separator(),
                _v2_text(footer_text),
            ]
            return _wrap_v2_container(children, accent_color)

        if status == "failed":
            exit_code = meta.get("exit_code")
            if exit_code is not None and str(exit_code).strip() != "":
                step_line = f"❌ **Failed** (exit code {exit_code})"
            else:
                step_line = "❌ **Failed**"
        elif status == "timed_out":
            step_line = "❌ **Timed out**"
        elif status == "unknown_exit":
            step_line = "❌ **Interrupted**"
        elif status == "cancelled":
            step_line = "🛑 **Cancelled**"
        else:
            step_line = f"❌ **{state_label}**"

        if status in ("failed", "timed_out", "unknown_exit"):
            err_source = recent_out or str(meta.get("error") or "").strip()
            if err_source:
                err_line = _extract_concise_error_line(err_source)
                if err_line:
                    err_snip = _v2_truncate_text(err_line.replace("`", ""), err_max)
                    step_line += f"\n-# ⚠️ {err_snip}"

        children = [
            _v2_header_component(header_text, avatar_url),
            _v2_separator(),
            _v2_text(step_line),
            _v2_separator(),
            _v2_text(footer_text),
        ]
        return _wrap_v2_container(children, accent_color)

    for limits in ((120, 180, 260, 120, 110), (90, 120, 200, 90, 80), (60, 70, 140, 60, 55)):
        payload = _assemble_payload(*limits)
        if _total_v2_text_chars(payload["components"]) <= FORGE_V2_MAX_CONTENT_CHARS:
            return payload
    return _assemble_payload(40, 40, 100, 40, 40)


def post_or_update_job_widget(
    task_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> Optional[int]:
    """Post or edit the live Components V2 checklist card (falling back to legacy embed on HTTP 400) for `task_id` inside #forge via REST API v10.

    Serializes concurrent caller updates (e.g. `start_job` parent vs `_run_job_worker_locked` child)
    under an exclusive per-task `widget.lock` so a job never double-posts an orphaned `STARTING` card.
    """
    task_dir = _get_job_dir(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    wlock_path = task_dir / "widget.lock"

    with open(wlock_path, "a+", encoding="utf-8") as wlock:
        try:
            fcntl.flock(wlock.fileno(), fcntl.LOCK_EX)
        except Exception:
            pass
        try:
            meta = _read_job_meta(task_id, db_path=db_path)
            if not meta:
                return None

            try:
                target_channel_id = int(forge_channel_id)
            except (TypeError, ValueError):
                target_channel_id = None
            if _is_vault_job(meta) and target_channel_id != VAULT_CHANNEL_ID:
                return None

            db_status = None
            db_msg_id = None
            try:
                with get_db_connection(db_path) as conn:
                    row = conn.execute(
                        "SELECT status, forge_message_id FROM forge_jobs WHERE id = ?",
                        (task_id,),
                    ).fetchone()
                    if row:
                        db_status = row["status"]
                        db_msg_id = row["forge_message_id"]
            except Exception:
                pass

            status_norm = str(db_status or meta.get("status") or "").strip().lower()
            is_terminal = status_norm in TERMINAL_JOB_STATUSES

            msg_id = meta.get("forge_message_id")
            if not msg_id and db_msg_id:
                msg_id = db_msg_id
            if db_status is not None and db_msg_id is None and is_terminal:
                msg_id = None
            if is_terminal and not msg_id:
                return None

            token = _get_discord_token(for_forge_channel=True)
            wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
            if not token and not wh:
                return None

            job_author = _resolve_job_author(meta)
            avatar_url = _resolve_agent_avatar_url(
                job_author,
                token,
                db_path=db_path,
                forge_channel_id=forge_channel_id,
            )
            payload = render_job_widget_v2_payload(task_id, db_path=db_path, avatar_url=avatar_url)

            if msg_id:
                ok_patch, patch_code = _patch_forge_channel_message(
                    int(msg_id),
                    payload=payload,
                    forge_channel_id=forge_channel_id,
                    token=token,
                    db_path=db_path,
                )
                if not ok_patch and patch_code == 400:
                    legacy_payload = {"content": "", "embeds": [render_job_widget_embed(task_id, db_path=db_path)]}
                    ok_patch, patch_code = _patch_forge_channel_message(
                        int(msg_id),
                        payload=legacy_payload,
                        forge_channel_id=forge_channel_id,
                        token=token,
                        db_path=db_path,
                    )
                if ok_patch:
                    return int(msg_id)
                if patch_code != 404:
                    return int(msg_id)
                if is_terminal:
                    # Terminal card was already pruned/deleted in Discord; clear stale message_id instead of re-posting.
                    try:
                        with get_db_connection(db_path) as conn:
                            conn.execute(
                                "UPDATE forge_jobs SET forge_message_id = NULL WHERE id = ?",
                                (task_id,),
                            )
                    except Exception:
                        pass
                    meta_file = task_dir / "meta.json"
                    if meta.get("forge_message_id") is not None and meta_file.exists():
                        try:
                            meta["forge_message_id"] = None
                            temp_file = task_dir / "meta.json.tmp"
                            temp_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
                            temp_file.replace(meta_file)
                        except Exception:
                            pass
                    return None

            job_ch_names: dict[int, str] | None = None
            raw_job_cid = meta.get("channel_id")
            raw_job_cname = str(meta.get("channel") or "").strip().lstrip("#")
            if raw_job_cid is not None and str(raw_job_cid).isdigit() and raw_job_cname:
                job_ch_names = {int(raw_job_cid): raw_job_cname}
            job_preview = _build_forge_card_push_preview(
                "Background Job",
                _humanize_job_name(meta.get("name")) or "Background Task",
                forge_channel_id=forge_channel_id,
                channel_names=job_ch_names,
            )
            new_msg_id = _post_forge_channel_message(
                payload=payload,
                forge_channel_id=forge_channel_id,
                token=token,
                db_path=db_path,
                preview_text=job_preview,
            )
            if new_msg_id:
                try:
                    with get_db_connection(db_path) as conn:
                        conn.execute(
                            "UPDATE forge_jobs SET forge_message_id = ? WHERE id = ?",
                            (new_msg_id, task_id),
                        )
                except Exception:
                    pass
                meta["forge_message_id"] = new_msg_id
                _write_job_meta(task_id, meta, db_path=db_path)
                return new_msg_id
        except Exception as e:
            print(f"[FORGE] Warning updating #forge widget for job {task_id}: {e}")
        finally:
            try:
                fcntl.flock(wlock.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
    return None


def update_job_completion_summary(
    task_id: str,
    *,
    summary: Optional[str] = None,
    summary_url: Optional[str] = None,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
) -> bool:
    """Persist a completion briefing summary and/or URL on a completed job and patch its #forge card in-place."""
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta or str(meta.get("status") or "").strip().lower() != "completed":
        return False

    norm_summary = " ".join(summary.split()) if isinstance(summary, str) else ""
    if len(norm_summary) > 260:
        norm_summary = norm_summary[:257].rstrip() + "..."
    norm_url = _v2_normalize_http_url(summary_url)
    if not norm_summary and not norm_url:
        return False

    if norm_summary:
        meta["summary"] = norm_summary
    if norm_url:
        meta["summary_url"] = norm_url
    _write_job_meta(task_id, meta, db_path=db_path)

    if meta.get("forge_message_id"):
        post_or_update_job_widget(task_id, db_path=db_path, forge_channel_id=forge_channel_id)
    return True


_LAST_REMOTE_CHANNEL_SWEEP_TS: float = 0.0
REMOTE_CHANNEL_SWEEP_INTERVAL_SECONDS: float = 60.0
EPHEMERAL_LIFECYCLE_MSG_TTL_SECONDS: float = 300.0
FAILED_JOB_WIDGET_TTL_SECONDS: float = 600.0
TERMINAL_JOB_STATUSES = ("completed", "failed", "cancelled", "timed_out", "unknown_exit")
TERMINAL_BUILD_STATUSES = ("completed", "failed", "cancelled")


def prune_completed_job_widgets(
    ttl_seconds: float = COMPLETED_WIDGET_TTL_SECONDS,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
    delete_remote: bool = True,
) -> list[str]:
    """Delete Discord embed cards in #forge for terminal background jobs (`completed`, `failed`, `cancelled`, `timed_out`, `unknown_exit`) older than `ttl_seconds` (or 10m for failed/interrupted jobs, or immediately if `cancelled` or superseded by a newer completed job in the same channel)."""
    now = time.time()
    cutoff = now - float(ttl_seconds)
    failed_cutoff = now - min(float(ttl_seconds), float(FAILED_JOB_WIDGET_TTL_SECONDS))
    pruned_ids: list[str] = []
    db_paths = [Path(db_path)] + _get_peer_forge_db_paths(db_path)

    token = _get_discord_token(for_forge_channel=True) if delete_remote else None
    headers = {"Authorization": f"Bot {token}"} if token else {}

    for target_db in db_paths:
        try:
            with get_db_connection(target_db) as conn:
                rows = conn.execute(
                    """
                    SELECT id, status, forge_message_id FROM forge_jobs
                    WHERE LOWER(status) IN ('completed', 'failed', 'cancelled', 'timed_out', 'unknown_exit')
                      AND forge_message_id IS NOT NULL
                      AND (
                          LOWER(status) = 'cancelled'
                          OR COALESCE(end_time, start_time) <= ?
                          OR (LOWER(status) IN ('failed', 'timed_out', 'unknown_exit') AND COALESCE(end_time, start_time) <= ?)
                          OR (
                              LOWER(status) IN ('failed', 'timed_out', 'unknown_exit')
                              AND EXISTS (
                                  SELECT 1 FROM forge_jobs j2
                                  WHERE j2.channel = forge_jobs.channel
                                    AND LOWER(j2.status) = 'completed'
                                    AND j2.id != forge_jobs.id
                                    AND COALESCE(j2.end_time, j2.start_time) >= COALESCE(forge_jobs.end_time, forge_jobs.start_time)
                              )
                          )
                      )
                    """,
                    (cutoff, failed_cutoff),
                ).fetchall()
        except Exception:
            continue

        for r in rows:
            j_id = r["id"]
            msg_id = r["forge_message_id"]
            deleted_ok = not delete_remote
            if delete_remote and token and msg_id:
                if _is_live_discord_blocked(requests.delete):
                    continue
                try:
                    url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id}"
                    resp = requests.delete(url, headers=headers, timeout=10)
                    if resp.status_code in (200, 204, 404):
                        deleted_ok = True
                except Exception:
                    pass
            if deleted_ok:
                try:
                    with get_db_connection(target_db) as conn:
                        conn.execute(
                            "UPDATE forge_jobs SET forge_message_id = NULL WHERE id = ?",
                            (j_id,),
                        )
                except Exception:
                    pass
                meta_file = _get_job_dir(j_id) / "meta.json"
                if meta_file.exists():
                    try:
                        m = json.loads(meta_file.read_text(encoding="utf-8"))
                        m["forge_message_id"] = None
                        meta_file.write_text(json.dumps(m, indent=2), encoding="utf-8")
                    except Exception:
                        pass
                if j_id not in pruned_ids:
                    pruned_ids.append(j_id)

    return pruned_ids


_EPHEMERAL_LIFECYCLE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^🔄\s*Reloading\s+.+?\s+bridge\s+in-place\b", re.IGNORECASE),
    re.compile(r"^🔄\s*Dispatching\s+full\s+.+?\s+Docker\s+container\s+restart\b", re.IGNORECASE),
    re.compile(r"^🟢\s*\*\*(?:Vulcan|Zero|Ivy)\s+is\s+online\s+and\s+ready\.\*\*", re.IGNORECASE),
)


def is_ephemeral_lifecycle_message(msg: dict) -> bool:
    """Return True if `msg` is a routine bot-authored bridge reload or startup check-in notice eligible for auto-expiry."""
    if not isinstance(msg, dict):
        return False
    if msg.get("pinned"):
        return False
    if msg.get("embeds"):
        return False
    if msg.get("components"):
        return False
    author = msg.get("author")
    if not isinstance(author, dict) or author.get("bot") is not True:
        return False
    content = str(msg.get("content") or "").strip()
    if not content:
        return False
    return any(pat.match(content) for pat in _EPHEMERAL_LIFECYCLE_PATTERNS)


def sweep_ephemeral_lifecycle_messages(
    channel_id: int,
    token: Optional[str] = None,
    ttl_seconds: float = EPHEMERAL_LIFECYCLE_MSG_TTL_SECONDS,
    limit: int = 50,
) -> list[str]:
    """Delete bot-authored bridge reload and startup check-in messages older than `ttl_seconds` in `channel_id`."""
    deleted_ids: list[str] = []
    if _is_live_discord_blocked(requests.get):
        return deleted_ids
    if not channel_id:
        return deleted_ids
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return deleted_ids
    if cid <= 0:
        return deleted_ids

    resolved_token = str(token).strip() if token else ""
    if not resolved_token:
        resolved_token = str(
            _get_discord_token(
                for_forge_channel=(cid == FORGE_CHANNEL_ID),
                for_channel_id=cid,
            )
            or ""
        ).strip()
    if not resolved_token:
        return deleted_ids

    clamped_limit = max(1, min(100, int(limit)))
    headers = {"Authorization": f"Bot {resolved_token}"}
    try:
        url = f"https://discord.com/api/v10/channels/{cid}/messages?limit={clamped_limit}"
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return deleted_ids
        messages = resp.json()
        if not isinstance(messages, list):
            return deleted_ids
    except Exception:
        return deleted_ids

    now = time.time()
    ttl = max(0.0, float(ttl_seconds))
    for msg in messages:
        try:
            if not is_ephemeral_lifecycle_message(msg):
                continue
            msg_id_raw = msg.get("id")
            if not msg_id_raw or int(msg_id_raw) == FORGE_HEADER_MESSAGE_ID:
                continue
            ts_str = msg.get("edited_timestamp") or msg.get("timestamp")
            msg_ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp() if ts_str else 0.0
            if msg_ts <= 0 or (now - msg_ts) < ttl:
                continue
            if _is_live_discord_blocked(requests.delete):
                continue
            del_url = f"https://discord.com/api/v10/channels/{cid}/messages/{msg_id_raw}"
            del_resp = requests.delete(del_url, headers=headers, timeout=10)
            if del_resp.status_code in (200, 204, 404):
                deleted_ids.append(str(msg_id_raw))
        except Exception:
            continue

    return deleted_ids


def _extract_v2_text_displays(components: Any) -> list[str]:
    """Recursively collect TextDisplay (`type == 10`) content strings from Components V2 payloads."""
    texts: list[str] = []
    if not isinstance(components, list):
        return texts
    for item in components:
        if not isinstance(item, dict):
            continue
        if item.get("type") == 10:
            content = item.get("content")
            if isinstance(content, str) and content.strip():
                texts.append(content)
        nested = item.get("components")
        if isinstance(nested, list):
            texts.extend(_extract_v2_text_displays(nested))
        accessory = item.get("accessory")
        if isinstance(accessory, dict):
            texts.extend(_extract_v2_text_displays([accessory]))
    return texts


_CHECKLIST_HEADER_STATUS_RE = re.compile(
    r"^-#\s+(?:✅\s+)?(?:Background Job\s+·\s+)?(Completed|Partially Completed|Failed|Timed Out|Continued in Thread|In Progress|Starting|Running|Queued|Awaiting Approval|Cancelled|Interrupted)\b",
    re.MULTILINE,
)
_CHECKLIST_FOOTER_RE = re.compile(
    r"^-#\s+(?:Finished\s+<t:\d+:t>\s+·\s+Duration\b|Started\s+<t:\d+:[Rt]>(?:\s+·\s+Elapsed\b)?|(?:<#\d+>|#\S+)\s+·\s+[^\n]+?\s+·\s+(?:Done\s+<t:\d+:t>|Started\s+<t:\d+:[Rt]>))",
    re.MULTILINE,
)
_CHECKLIST_HEADERLESS_FOOTER_RE = re.compile(
    r"^-#\s+(In Progress|Completed|Partially Completed|Failed|Timed Out|Interrupted|Continued in Thread|Updating Plan|Retrying)"
    r"(?:\s*·\s*\d+/\d+)?"
    r"\s*·\s*(?:Finished\s+<t:\d+:t>\s+·\s+Duration\b|Started\s+<t:\d+:[Rt]>|<t:\d+:t>|(?:Elapsed\s+)?\d+[hms](?:\s+\d+[ms])*(?:\s*·\s*<t:\d+:t>)?\s*$)",
    re.MULTILINE,
)
_CHECKLIST_BODY_INDICATORS: tuple[str, ...] = (
    "✅",
    "🔄",
    "❌",
    "⏭️",
    "○",
    "⏸️",
    "⚠️",
    "-# Task ",
    "-# Waiting for steps...",
    "-# … and ",
)
_CHECKLIST_TERMINAL_STATES: frozenset[str] = frozenset(
    {
        "Completed",
        "Partially Completed",
        "Failed",
        "Timed Out",
        "Continued in Thread",
        "Cancelled",
        "Interrupted",
    }
)


def is_stale_forge_checklist_card(msg: dict, cutoff: float, now: float) -> bool:
    """Return True if `msg` is a Components V2 checklist card in #forge eligible for cleanup."""
    if not isinstance(msg, dict) or msg.get("pinned") or msg.get("embeds"):
        return False
    author = msg.get("author")
    if not isinstance(author, dict) or author.get("bot") is not True:
        return False
    components = msg.get("components") or []
    if not isinstance(components, list) or not any(
        isinstance(c, dict) and c.get("type") == 17 for c in components
    ):
        return False

    text_blocks = _extract_v2_text_displays(components)
    if not text_blocks:
        return False
    joined = "\n".join(text_blocks)
    if re.search(r"^#{2,3}\s+\S", joined, re.MULTILINE):
        status_match = _CHECKLIST_HEADER_STATUS_RE.search(joined)
        if not status_match or not _CHECKLIST_FOOTER_RE.search(joined):
            return False
    else:
        status_match = _CHECKLIST_HEADERLESS_FOOTER_RE.search(joined)
        if not status_match or not any(indicator in joined for indicator in _CHECKLIST_BODY_INDICATORS):
            return False

    ts_str = msg.get("edited_timestamp") or msg.get("timestamp")
    msg_ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp() if ts_str else 0.0
    if msg_ts <= 0:
        return False

    state_label = status_match.group(1)
    if state_label in _CHECKLIST_TERMINAL_STATES:
        return msg_ts <= cutoff
    return (now - msg_ts) >= 7200.0


def _sweep_stale_forge_channel_embeds(
    cutoff: float,
    forge_channel_id: int,
    token: str,
    db_paths: list[Path],
) -> list[str]:
    """Channel-level sweep: delete terminal (`completed`, `failed`, `cancelled`, `timed_out`, `unknown_exit`) #forge embed cards older than `cutoff`,
    immediately delete `cancelled` cards, immediately delete duplicate or orphaned `STARTING` cards, and delete stale Components V2 checklist cards.
    """
    swept_ids: list[str] = []
    if _is_live_discord_blocked(requests.get):
        return swept_ids
    headers = {"Authorization": f"Bot {token}"}
    try:
        url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages?limit=50"
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            return swept_ids
        messages = resp.json()
        if not isinstance(messages, list):
            return swept_ids
    except Exception:
        return swept_ids

    now = time.time()
    seen_entity_ids: set[str] = set()

    for msg in messages:
        try:
            msg_id_raw = msg.get("id")
            if not msg_id_raw or int(msg_id_raw) == FORGE_HEADER_MESSAGE_ID:
                continue
            if is_ephemeral_lifecycle_message(msg):
                ts_str = msg.get("edited_timestamp") or msg.get("timestamp")
                msg_ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp() if ts_str else 0.0
                if (
                    msg_ts > 0
                    and (now - msg_ts) >= EPHEMERAL_LIFECYCLE_MSG_TTL_SECONDS
                    and not _is_live_discord_blocked(requests.delete)
                ):
                    del_url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id_raw}"
                    del_resp = requests.delete(del_url, headers=headers, timeout=10)
                    if del_resp.status_code in (200, 204, 404):
                        swept_ids.append(f"lifecycle-{msg_id_raw}")
                continue
            if is_stale_forge_checklist_card(msg, cutoff=cutoff, now=now):
                if not _is_live_discord_blocked(requests.delete):
                    del_url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id_raw}"
                    del_resp = requests.delete(del_url, headers=headers, timeout=10)
                    if del_resp.status_code in (200, 204, 404):
                        swept_ids.append(f"checklist-{msg_id_raw}")
                continue
            embeds = msg.get("embeds") or []
            if not embeds:
                continue
            emb = embeds[0]
            title = str(emb.get("title") or "")
            desc = str(emb.get("description") or "")
            first_line = desc.splitlines()[0] if desc else ""
            footer_text = str((emb.get("footer") or {}).get("text") or "")
            id_match = re.search(r"(?:Build\s+ID:\s*|Job\s+ID:\s*|\b)((?:fg|dt)-[A-Za-z0-9_-]+)", footer_text)
            entity_id = id_match.group(1) if id_match else f"msg-{msg_id_raw}"

            ts_str = msg.get("edited_timestamp") or msg.get("timestamp")
            msg_ts = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp() if ts_str else 0.0

            found_in_db = False
            db_status = ""
            db_ts = 0.0
            for target_db in db_paths:
                try:
                    with get_db_connection(target_db) as conn:
                        if id_match:
                            if entity_id.startswith("fg-"):
                                row = conn.execute(
                                    "SELECT status, updated_at, created_at FROM forge_builds WHERE id = ?",
                                    (entity_id,),
                                ).fetchone()
                                if row:
                                    found_in_db = True
                                    db_status = str(row["status"] or "").strip().lower()
                                    db_ts = float(row["updated_at"] or row["created_at"] or 0.0)
                                    break
                            elif entity_id.startswith("dt-"):
                                row = conn.execute(
                                    "SELECT status, end_time, start_time FROM forge_jobs WHERE id = ?",
                                    (entity_id,),
                                ).fetchone()
                                if row:
                                    found_in_db = True
                                    db_status = str(row["status"] or "").strip().lower()
                                    db_ts = float(row["end_time"] or row["start_time"] or 0.0)
                                    break
                        else:
                            row = conn.execute(
                                "SELECT id, status, updated_at, created_at FROM forge_builds WHERE forge_message_id = ?",
                                (int(msg_id_raw),),
                            ).fetchone()
                            if row:
                                entity_id = str(row["id"])
                                found_in_db = True
                                db_status = str(row["status"] or "").strip().lower()
                                db_ts = float(row["updated_at"] or row["created_at"] or 0.0)
                                break
                            row = conn.execute(
                                "SELECT id, status, end_time, start_time FROM forge_jobs WHERE forge_message_id = ?",
                                (int(msg_id_raw),),
                            ).fetchone()
                            if row:
                                entity_id = str(row["id"])
                                found_in_db = True
                                db_status = str(row["status"] or "").strip().lower()
                                db_ts = float(row["end_time"] or row["start_time"] or 0.0)
                                break
                except Exception:
                    continue

            is_duplicate_entity = False
            if id_match or found_in_db:
                if entity_id in seen_entity_ids:
                    is_duplicate_entity = True
                else:
                    seen_entity_ids.add(entity_id)

            is_notice_card = desc.lstrip().startswith("**NOTICE**")
            is_decision_card = (
                title.startswith("🛡️")
                or footer_text == "Expired without action"
                or footer_text.endswith("· Executing...")
                or footer_text.startswith(("Approved & Executed", "Dismissed · ", "Failed · "))
            )
            if is_notice_card and not found_in_db and not id_match:
                continue

            is_build_card = entity_id.startswith("fg-") or (
                not is_notice_card
                and not is_decision_card
                and bool(re.search(r"\*\*\d+/\d+\*\*\s+chunks\b", first_line))
            )
            is_job_card = entity_id.startswith("dt-") or (
                not is_notice_card
                and not is_decision_card
                and not is_build_card
                and (
                    "**Command:**" in desc
                    or ("· ⏱️ " in first_line and "chunks" not in first_line)
                )
            )

            is_cancelled = title.startswith("🛑") or desc.startswith("**CANCELLED**")
            is_failed_dt = (
                is_job_card
                and (
                    title.startswith(("❌", "⏱️", "⚠️"))
                    or desc.startswith(("**FAILED**", "**TIMED OUT**", "**INTERRUPTED**", "**UNKNOWN EXIT**"))
                )
            )
            is_terminal = (
                is_cancelled
                or is_failed_dt
                or title.startswith(("✅", "❌", "⏱️"))
                or desc.startswith(("**COMPLETED**", "**FAILED**", "**TIMED OUT**", "**INTERRUPTED**", "**UNKNOWN EXIT**"))
            )

            if found_in_db:
                if db_status == "cancelled":
                    is_cancelled = True
                if entity_id.startswith("dt-") and db_status in ("failed", "timed_out", "unknown_exit"):
                    is_failed_dt = True
                if db_status in ("completed", "failed", "cancelled", "timed_out", "unknown_exit"):
                    is_terminal = True
            elif msg_ts > 0 and (now - msg_ts) >= 7200.0:
                is_active_build = (
                    is_build_card
                    and desc.startswith(("**RUNNING**", "**QUEUED**", "**AWAITING APPROVAL**"))
                )
                is_active_job = (
                    is_job_card
                    and desc.startswith(("**RUNNING**", "**STARTING**"))
                )
                if id_match or is_active_build or is_active_job:
                    is_terminal = True

            is_stuck_starting = (
                not is_notice_card
                and not is_decision_card
                and (title.startswith("⏳") or desc.startswith("**STARTING**"))
                and msg_ts > 0
                and (now - msg_ts) >= 120.0
            )
            failed_dt_cutoff = now - min(max(0.0, now - cutoff), float(FAILED_JOB_WIDGET_TTL_SECONDS))
            effective_ts = db_ts if (db_ts > 0 and (msg_ts <= 0 or db_ts < msg_ts)) else msg_ts

            should_delete = (
                is_duplicate_entity
                or is_cancelled
                or is_stuck_starting
                or (is_failed_dt and effective_ts > 0 and effective_ts <= failed_dt_cutoff)
                or (is_terminal and effective_ts > 0 and effective_ts <= cutoff)
            )
            if not should_delete:
                continue
            if _is_live_discord_blocked(requests.delete):
                continue

            del_url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id_raw}"
            del_resp = requests.delete(del_url, headers=headers, timeout=10)
            if del_resp.status_code in (200, 204, 404):
                swept_ids.append(entity_id)
                if not is_duplicate_entity:
                    for target_db in db_paths:
                        try:
                            with get_db_connection(target_db) as conn:
                                conn.execute(
                                    "UPDATE forge_builds SET forge_message_id = NULL WHERE forge_message_id = ?",
                                    (int(msg_id_raw),),
                                )
                                conn.execute(
                                    "UPDATE forge_jobs SET forge_message_id = NULL WHERE forge_message_id = ?",
                                    (int(msg_id_raw),),
                                )
                        except Exception:
                            pass
        except Exception:
            continue

    return swept_ids


def prune_completed_build_widgets(
    ttl_seconds: float = COMPLETED_WIDGET_TTL_SECONDS,
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
    delete_remote: bool = True,
    force_channel_sweep: bool = False,
) -> list[str]:
    """Delete Discord embed cards in #forge for terminal builds and background jobs older than `ttl_seconds` (default 1h), or immediately when cancelled."""
    global _LAST_REMOTE_CHANNEL_SWEEP_TS
    now = time.time()
    cutoff = now - float(ttl_seconds)
    pruned_ids: list[str] = []
    db_paths = [Path(db_path)] + _get_peer_forge_db_paths(db_path)

    token = _get_discord_token(for_forge_channel=True) if delete_remote else None
    headers = {"Authorization": f"Bot {token}"} if token else {}

    for target_db in db_paths:
        try:
            with get_db_connection(target_db) as conn:
                rows = conn.execute(
                    """
                    SELECT id, status, forge_message_id FROM forge_builds
                    WHERE LOWER(status) IN ('completed', 'failed', 'cancelled')
                      AND forge_message_id IS NOT NULL
                      AND forge_message_id > 0
                      AND (LOWER(status) = 'cancelled' OR updated_at <= ?)
                    """,
                    (cutoff,),
                ).fetchall()
        except Exception:
            continue

        for r in rows:
            b_id = r["id"]
            msg_id = r["forge_message_id"]
            deleted_ok = not delete_remote
            if delete_remote and token and msg_id:
                if _is_live_discord_blocked(requests.delete):
                    continue
                try:
                    url = f"https://discord.com/api/v10/channels/{forge_channel_id}/messages/{msg_id}"
                    resp = requests.delete(url, headers=headers, timeout=10)
                    if resp.status_code in (200, 204, 404):
                        deleted_ok = True
                except Exception:
                    pass
            if deleted_ok:
                try:
                    with get_db_connection(target_db) as conn:
                        conn.execute(
                            "UPDATE forge_builds SET forge_message_id = NULL WHERE id = ?",
                            (b_id,),
                        )
                except Exception:
                    pass
                if b_id not in pruned_ids:
                    pruned_ids.append(b_id)

    pruned_job_ids = prune_completed_job_widgets(
        ttl_seconds=ttl_seconds,
        db_path=db_path,
        forge_channel_id=forge_channel_id,
        delete_remote=delete_remote,
    )
    all_pruned = pruned_ids + [jid for jid in pruned_job_ids if jid not in pruned_ids]

    if delete_remote and token and (
        force_channel_sweep or (now - _LAST_REMOTE_CHANNEL_SWEEP_TS) >= REMOTE_CHANNEL_SWEEP_INTERVAL_SECONDS
    ):
        _LAST_REMOTE_CHANNEL_SWEEP_TS = now
        swept = _sweep_stale_forge_channel_embeds(
            cutoff=cutoff,
            forge_channel_id=forge_channel_id,
            token=token,
            db_paths=db_paths,
        )
        for sid in swept:
            if sid not in all_pruned:
                all_pruned.append(sid)

    return all_pruned


def _is_home_turf_channel(channel_id: int | str | None) -> bool:
    """Return True if channel_id belongs to a home channel (and not Crab Cavern / external)."""
    if channel_id is None or str(channel_id).strip() == "":
        return False
    try:
        cid = int(channel_id)
    except (ValueError, TypeError):
        return False

    brief_channel_id = 1574655816236269569
    home_turf_ids: set[int] = {
        ZERO_CHAT_CHANNEL_ID,
        ZERO_OPS_CHANNEL_ID,
        FORGE_CHANNEL_ID,
        BASEBALL_CHANNEL_ID,
        brief_channel_id,
    }
    crab_ids: set[int] = set()
    is_home_fn = None
    try:
        from tools.bridge_state import (
            CRAB_CAVERN_CHANNEL_IDS,
            DEFAULT_HOME_CHANNELS,
            get_runtime_rules,
            is_home_channel,
        )
        crab_ids.update(int(x) for x in CRAB_CAVERN_CHANNEL_IDS)
        home_turf_ids.update(int(x) for x in DEFAULT_HOME_CHANNELS)
        home_turf_ids.update(int(x) for x in get_runtime_rules().get("home_channel_ids", []))
        is_home_fn = is_home_channel
    except ImportError:
        try:
            from bridge_state import (
                CRAB_CAVERN_CHANNEL_IDS,
                DEFAULT_HOME_CHANNELS,
                get_runtime_rules,
                is_home_channel,
            )
            crab_ids.update(int(x) for x in CRAB_CAVERN_CHANNEL_IDS)
            home_turf_ids.update(int(x) for x in DEFAULT_HOME_CHANNELS)
            home_turf_ids.update(int(x) for x in get_runtime_rules().get("home_channel_ids", []))
            is_home_fn = is_home_channel
        except ImportError:
            pass

    if cid in crab_ids:
        return False
    if cid in home_turf_ids:
        return True
    if is_home_fn is not None:
        try:
            return bool(is_home_fn(cid))
        except Exception:
            pass
    return False


def _is_non_blast_radius_file(filepath: str) -> bool:
    """Return True if filepath is a pure test, markdown/prompt doc, or example config file."""
    if not filepath:
        return True
    p = Path(filepath)
    name = p.name.lower()
    parts = [part.lower() for part in p.parts]
    if (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.go")
        or ".test." in name
        or ".spec." in name
        or "tests" in parts
    ):
        return True
    if name.endswith(".md") or name.endswith(".example") or ".example." in name:
        return True
    if "prompts" in parts or "docs" in parts:
        return True
    return False


def _is_explicit_approval_prompt(prompt_text: str) -> bool:
    """Return True if prompt_text matches an explicit approval/enqueue directive or build failure envelope."""
    if not prompt_text:
        return False
    pt = prompt_text.strip().lower()
    if "[forge build failure envelope" in pt:
        return True
    # If this is a mid-turn steering envelope, check whether the original in-flight task
    # was an explicit approval/button directive (so an additive follow-up doesn't lose approval).
    if "[user mid-turn steering update]" in pt and "[original in-flight task being executed]:" in pt:
        m = re.search(
            r"\[original in-flight task being executed\]:\s*\"?(.+?)\"?\s*(?:\[new directive received mid-turn\]|$)",
            pt,
            flags=re.DOTALL,
        )
        if m:
            orig_task = m.group(1).strip().strip('"').strip()
            if orig_task and orig_task != pt and _is_explicit_approval_prompt(orig_task):
                return True
    question_markers = (
        "?",
        "should we",
        "what if",
        "tell me more",
    )
    if any(qm in pt for qm in question_markers):
        return False
    exact_affirmatives = {
        "yes",
        "yes please",
        "yes, please",
        "yeah",
        "yep",
        "yup",
        "sure",
        "sounds good",
        "do it",
        "ok",
        "okay",
    }
    if pt.rstrip(".!") in exact_affirmatives:
        return True
    directives = (
        "queue fix",
        "queue forge",
        "queue build",
        "queue this",
        "queue it",
        "queue plan",
        "queue retry",
        "queue wave",
        "enqueue",
        "approve",
        "approved",
        "ship it",
        "do it",
        "do both",
        "fix it",
        "fix both",
        "fix this",
        "build it",
        "build this",
        "run it",
        "run both",
        "patch it",
        "patch both",
        "let's do",
        "lets do",
        "let us do",
        "let's go",
        "lets go",
        "go ahead",
        "go for it",
        "make it happen",
        "wire it up",
        "kick it off",
        "persist ",
        "proceed",
        "lgtm",
        "retry",
        "re-try",
        "yes please",
        "[forge build failure envelope",
    )
    return any(d in pt for d in directives)


_PROACTIVE_ENVELOPE_MARKERS: tuple[str, ...] = (
    "[scheduled",
    "[cron",
    "[proactive",
    "[sidecar",
    "[system reboot",
    "[forge build completion envelope",
    "[detached job",
    "[detached task",
    "[background task",
    "[heartbeat",
    "[morning digest",
    "[nightly ",
    "[autonomous ",
    "[automated ",
    "[outbox",
    "[brief ",
)

_IMPERATIVE_QUESTION_MARKERS: tuple[str, ...] = (
    "?",
    "should we",
    "what if",
    "tell me more",
    "can you explain",
    "could you explain",
    "would you recommend",
    "do you think",
)


def _is_non_question_human_home_prompt(prompt_text: str) -> bool:
    """Return True if prompt_text is a direct, non-question human prompt (not a proactive/background turn)."""
    if not isinstance(prompt_text, str) or not prompt_text.strip():
        return False

    raw = prompt_text.strip()
    raw_lower = raw.lower()
    if any(marker in raw_lower for marker in _PROACTIVE_ENVELOPE_MARKERS):
        return False

    active = raw
    mid_turn_match = re.search(
        r"\[NEW DIRECTIVE RECEIVED MID-TURN\]:\s*(.+?)(?:\n\s*CRITICAL INSTRUCTIONS FOR REVISED TURN:|$)",
        active,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if mid_turn_match:
        active = mid_turn_match.group(1).strip().strip('"').strip("'").strip()
    else:
        marker_matches = list(
            re.finditer(r"(?:\[CURRENT USER PROMPT\]:|--- END [^\r\n]*?---)", active)
        )
        if marker_matches:
            active = active[marker_matches[-1].end() :].strip()

    lines = active.splitlines()
    idx = 0
    in_header_block = False
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if re.match(r"^\[[^\]]+\]", stripped):
            in_header_block = True
            idx += 1
            continue
        if in_header_block and stripped.startswith(("•", "- ", "* ")):
            idx += 1
            continue
        break

    cleaned = "\n".join(lines[idx:]).strip()
    if not cleaned:
        return False

    cleaned_lower = cleaned.lower()
    if any(qm in cleaned_lower for qm in _IMPERATIVE_QUESTION_MARKERS):
        return False
    return True


MAX_SILENT_REQUEUE_DEPTH = 2


def _get_max_silent_requeue_depth() -> int:
    """Return configured max silent auto-requeue depth (env FORGE_MAX_SILENT_REQUEUE_DEPTH, default 2)."""
    raw = os.environ.get("FORGE_MAX_SILENT_REQUEUE_DEPTH", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return MAX_SILENT_REQUEUE_DEPTH


def _get_parent_failed_chunk_ledger_lines(conn: sqlite3.Connection, parent_build_id: str) -> list[str]:
    """Return formatted attempt ledger lines from the immediate parent build's failed chunk."""
    pid = str(parent_build_id or "").strip()
    if not pid:
        return []
    try:
        rows = conn.execute(
            """
            SELECT status, attempt_ledger_json FROM forge_chunks
            WHERE build_id = ?
            ORDER BY CASE WHEN status = 'failed' THEN 0 ELSE 1 END, chunk_index ASC
            """,
            (pid,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    for row in rows:
        ledger = _parse_json_value(_row_get(row, "attempt_ledger_json"), [])
        if isinstance(ledger, list) and ledger:
            lines = format_attempt_ledger_lines(ledger)
            if lines:
                return lines
    return []


def resolve_retry_lineage(plan: dict, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Resolve cross-build retry lineage, requeue depth, and parent failed-chunk ledger lines."""
    if not isinstance(plan, dict):
        return {
            "is_retry": False,
            "parent_build_id": "",
            "root_build_id": "",
            "requeue_depth": 0,
            "prior_ledger_lines": [],
        }

    explicit_parent = str(plan.get("retry_of_build_id") or "").strip()
    is_retry = (plan.get("is_retry") is True) or bool(explicit_parent)
    if not is_retry:
        return {
            "is_retry": False,
            "parent_build_id": "",
            "root_build_id": "",
            "requeue_depth": 0,
            "prior_ledger_lines": [],
        }

    parent_build_id = explicit_parent
    root_build_id = explicit_parent
    requeue_depth = 1
    prior_ledger_lines: list[str] = []

    if db_path and Path(db_path).exists():
        try:
            with get_db_connection(db_path) as conn:
                if not parent_build_id:
                    origin_cid = plan.get("origin_channel_id")
                    repo_key = _normalize_repo_basename(plan.get("repo") or "/workspace")
                    if origin_cid is not None and str(origin_cid).strip():
                        cutoff_ts = time.time() - 7200.0
                        cid_val = int(origin_cid) if str(origin_cid).isdigit() else origin_cid
                        rows = conn.execute(
                            """
                            SELECT id, repo, updated_at FROM forge_builds
                            WHERE origin_channel_id = ?
                              AND status = 'failed'
                              AND updated_at >= ?
                            ORDER BY updated_at DESC
                            LIMIT 25
                            """,
                            (cid_val, cutoff_ts),
                        ).fetchall()
                        for r in rows:
                            if _normalize_repo_basename(r["repo"]) == repo_key:
                                parent_build_id = str(r["id"] or "").strip()
                                break

                if parent_build_id:
                    prior_ledger_lines = _get_parent_failed_chunk_ledger_lines(conn, parent_build_id)
                    visited: set[str] = set()
                    cur_id = parent_build_id
                    hops = 0
                    max_depth_seen = 1
                    last_valid_root = parent_build_id

                    while cur_id and cur_id not in visited:
                        visited.add(cur_id)
                        row = conn.execute(
                            "SELECT * FROM forge_builds WHERE id = ?",
                            (cur_id,),
                        ).fetchone()
                        if not row:
                            break
                        hops += 1
                        last_valid_root = cur_id
                        stored_depth_raw = _row_get(row, "requeue_depth", 0)
                        try:
                            stored_depth = max(0, int(stored_depth_raw or 0))
                        except (TypeError, ValueError):
                            stored_depth = 0
                        max_depth_seen = max(max_depth_seen, hops + stored_depth)

                        next_parent = str(_row_get(row, "retry_of_build_id", "") or "").strip()
                        if not next_parent:
                            stored_root = str(_row_get(row, "retry_root_build_id", "") or "").strip()
                            if stored_root:
                                last_valid_root = stored_root
                            break
                        cur_id = next_parent

                    requeue_depth = max_depth_seen
                    root_build_id = last_valid_root
        except Exception:
            pass

    return {
        "is_retry": True,
        "parent_build_id": parent_build_id,
        "root_build_id": root_build_id,
        "requeue_depth": requeue_depth,
        "prior_ledger_lines": prior_ledger_lines,
    }


def evaluate_plan_approval_gate(
    plan: dict,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    in_flight_path: Path | str = DATA_DIR / "in_flight_turn.json",
    db_path: Path | str = FORGE_DB_PATH,
) -> tuple[bool, list[str]]:
    """Evaluate whether a ForgePlan requires an interactive Approve | Edit | Dismiss Decision Card before execution.

    Thresholds:
    - Auto-Execute Immediately (Fast Tier 2): 1 chunk, <6 production target files, touches_core_bridge=False, no >180s (>=4 scratch runs) calibration pass.
    - Explicit Bypass:
      1. plan['approved'] is True or plan['skip_approval'] is True when FORGE_APPROVED_CARD_EXECUTION=1.
      2. Plan is a retry: plan['is_retry'] is True or bool(str(plan.get('retry_of_build_id') or '').strip()).
      3. DB-verified edited Decision Card launch: plan['approved_edit_of_decision_id'] matches a forge_decisions row with handler_type='forge_enqueue', status='edited_approved', and resolved_at within the last 1800s.
      4. Active in-flight turn in a home channel has from_choice_button=True, contains '[FORGE BUILD FAILURE ENVELOPE', matches an explicit approval directive, OR plan['approved'] is True with an active non-question human home turn in in_flight_turn.json.
      5. Recent failed build in forge_builds for the same origin_channel_id and repo updated within 7200s.
    - Require Approval (Stage Decision Card):
      1. Explicit requires_approval=True (overrides retry bypass).
      2. Multi-chunk pipeline (>=2 chunks or tier >= 3).
      3. Wide blast radius (>=6 distinct production target files across chunks) or touches_core_bridge=True.
      4. Enqueued after a >180s (>=4 scratch runs) calibration/analysis pass in the current turn.
    """
    if (
        os.environ.get("FORGE_APPROVED_CARD_EXECUTION") == "1"
        and (plan.get("approved") is True or plan.get("skip_approval") is True)
    ):
        return False, []

    lineage = resolve_retry_lineage(plan, db_path=db_path)
    max_requeue_depth = _get_max_silent_requeue_depth()
    retry_cap_exceeded = bool(
        lineage["is_retry"]
        and not plan.get("override_retry_cap")
        and lineage["requeue_depth"] > max_requeue_depth
    )

    # Check for retry auto-start and explicit approval bypasses (unless plan explicitly requires approval or hits retry cap)
    if not plan.get("requires_approval") and not retry_cap_exceeded:
        # 1. Direct retry flags in plan
        if plan.get("is_retry") is True or bool(str(plan.get("retry_of_build_id") or "").strip()):
            return False, []

        # 1b. DB-verified plain-English edit launch bypass
        edited_dec_id = str(plan.get("approved_edit_of_decision_id") or "").strip()
        if edited_dec_id and db_path:
            try:
                db_p = Path(db_path)
                if db_p.exists():
                    with get_db_connection(db_path) as conn:
                        cutoff_ts = time.time() - 1800.0
                        row = conn.execute(
                            """
                            SELECT 1 FROM forge_decisions
                            WHERE id = ?
                              AND handler_type = 'forge_enqueue'
                              AND status = 'edited_approved'
                              AND resolved_at IS NOT NULL
                              AND resolved_at >= ?
                            LIMIT 1
                            """,
                            (edited_dec_id, cutoff_ts),
                        ).fetchone()
                        if row:
                            return False, []
            except Exception:
                pass

        # 2. Check for choice-button provenance, failure envelope, or approval directives in in_flight_turn.json
        try:
            ifp = Path(in_flight_path)
            if ifp.exists():
                st_raw = ifp.read_text(encoding="utf-8")
                if_data = json.loads(st_raw) if st_raw.strip() else {}
                if isinstance(if_data, dict):
                    origin_cid_raw = plan.get("origin_channel_id")
                    origin_cid_str = str(origin_cid_raw or "")
                    target_cid = str(plan.get("origin_thread_id") or origin_cid_raw or "")
                    is_home_origin = _is_home_turf_channel(origin_cid_raw)

                    origin_prompts: list[str] = []
                    if target_cid and isinstance(if_data.get(target_cid), dict):
                        origin_prompts.append(str(if_data[target_cid].get("prompt") or ""))
                    if origin_cid_str and origin_cid_str != target_cid and isinstance(if_data.get(origin_cid_str), dict):
                        origin_prompts.append(str(if_data[origin_cid_str].get("prompt") or ""))
                    if if_data.get("prompt"):
                        top_cid = str(if_data.get("channel_id") or "")
                        if not top_cid or top_cid in {target_cid, origin_cid_str}:
                            origin_prompts.append(str(if_data["prompt"]))

                    if is_home_origin:
                        for cid_key in (target_cid, origin_cid_str):
                            if cid_key and isinstance(if_data.get(cid_key), dict):
                                if if_data[cid_key].get("from_choice_button") is True:
                                    return False, []
                        if if_data.get("from_choice_button") is True:
                            top_cid = str(if_data.get("channel_id") or "")
                            if not top_cid or top_cid in {target_cid, origin_cid_str}:
                                return False, []
                        if plan.get("approved") is True and any(
                            _is_non_question_human_home_prompt(p) for p in origin_prompts
                        ):
                            return False, []

                    prompts_to_check: list[str] = list(origin_prompts)
                    if if_data.get("prompt") and str(if_data["prompt"]) not in prompts_to_check:
                        prompts_to_check.append(str(if_data["prompt"]))
                    for k, v in if_data.items():
                        if isinstance(v, dict) and v.get("prompt"):
                            prompts_to_check.append(str(v["prompt"]))

                    for p in prompts_to_check:
                        p_lower = p.lower()
                        if "[forge build failure envelope" in p_lower:
                            return False, []
                        if _is_explicit_approval_prompt(p):
                            return False, []
        except Exception:
            pass

        # 3. Check for recent failed build in forge_builds for same origin_channel_id and repo within 7200s
        origin_cid = plan.get("origin_channel_id")
        repo_str = str(plan.get("repo") or "/workspace").strip()
        if origin_cid and db_path:
            try:
                db_p = Path(db_path)
                if db_p.exists():
                    with get_db_connection(db_path) as conn:
                        cutoff_ts = time.time() - 7200.0
                        cid_val = int(origin_cid) if str(origin_cid).isdigit() else origin_cid
                        row = conn.execute(
                            """
                            SELECT 1 FROM forge_builds
                            WHERE origin_channel_id = ?
                              AND repo = ?
                              AND status = 'failed'
                              AND updated_at >= ?
                            LIMIT 1
                            """,
                            (cid_val, repo_str, cutoff_ts),
                        ).fetchone()
                        if row:
                            return False, []
            except Exception:
                pass

    reasons: list[str] = []
    if retry_cap_exceeded:
        reasons.append(
            f"Silent auto-requeue retry cap reached (depth {lineage['requeue_depth']} > max {max_requeue_depth})"
        )
    if plan.get("requires_approval") is True:
        reasons.append("Explicit requires_approval flag set on plan")

    chunks = plan.get("chunks") or []
    tier = int(plan.get("tier") or (3 if len(chunks) > 1 else 2))
    if len(chunks) >= 2 or tier >= 3:
        reasons.append(f"Multi-chunk Tier 3 pipeline ({len(chunks)} chunks)")

    prod_files: list[str] = []
    for ch in chunks:
        for tf in _normalize_file_list(ch.get("target_files", [])):
            if not _is_non_blast_radius_file(tf) and tf not in prod_files:
                prod_files.append(tf)
    if len(prod_files) >= 6:
        reasons.append(f"Wide file blast radius ({len(prod_files)} target files)")

    if _detect_touches_core_bridge(plan):
        reasons.append("Touches core bridge or hook infrastructure")

    try:
        bs_path = Path(batch_state_path)
        if bs_path.exists():
            st = json.loads(bs_path.read_text(encoding="utf-8"))
            now_ts = time.time()
            last_t = float(st.get("last_time", 0.0) or 0.0)
            start_t = float(st.get("turn_start_time", now_ts) or now_ts)
            total_scratch = int(st.get("total_scratch_runs", 0) or 0)
            if (now_ts - last_t) <= 900.0 and (now_ts - start_t) > 180.0 and total_scratch >= 4:
                reasons.append(
                    f"Post-calibration code changes ({total_scratch} calibration/scratch runs over {int(now_ts - start_t)}s)"
                )
    except Exception:
        pass

    return len(reasons) > 0, reasons


def stage_plan_approval_decision(
    plan: dict,
    reasons: list[str],
    db_path: Path | str = FORGE_DB_PATH,
    post_to_discord: bool = True,
    allow_overlap: bool = False,
) -> dict:
    """Validate a ForgePlan, persist it toforge_plans/, and stage an Approve | Edit | Dismiss Decision Card."""
    if isinstance(plan, dict):
        _normalize_forge_plan_in_place(plan, from_enqueue=True)
    valid, reason = validate_forge_plan(plan)
    if not valid:
        raise ValueError(f"Invalid ForgePlan: {reason}")
    if isinstance(plan, dict):
        plan["created_by"] = _resolve_enqueue_spec_author(plan)

    if not allow_overlap and not plan.get("allow_overlap"):
        overlaps = check_target_file_overlap(plan, db_path=db_path)
        if overlaps:
            ov = overlaps[0]
            raise ValueError(
                f"Target file overlap detected: '{ov['file']}' is already queued/running in build "
                f"'{ov['build_id']}' ({ov['build_title']} / {ov['chunk_title']}). "
                "Wait for the active build to complete or pass allow_overlap=True."
            )

    now = time.time()
    slug = re.sub(r"[^a-z0-9]+", "-", plan["title"].lower()).strip("-")[:24] or "build"
    plans_dir = Path(db_path).parent / "forge_plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    plan_copy = dict(plan)
    plan_copy["approved"] = True
    if allow_overlap:
        plan_copy["allow_overlap"] = True
    plan_file_path = plans_dir / f"plan-{int(now)}-{slug}.json"
    plan_file_path.write_text(json.dumps(plan_copy, indent=2), encoding="utf-8")

    chunks = plan.get("chunks") or []
    all_files: list[str] = []
    chunk_bullets: list[str] = []
    for idx, ch in enumerate(chunks):
        t_files = _normalize_file_list(ch.get("target_files", []))
        for tf in t_files:
            if tf not in all_files:
                all_files.append(tf)
        files_str = ", ".join(f"`{Path(f).name}`" for f in t_files[:3])
        if len(t_files) > 3:
            files_str += f" (+{len(t_files) - 3} more)"
        chunk_bullets.append(f"  - **Chunk {idx + 1}:** {ch['title'].strip()} ({files_str})")

    raw_title = str(plan["title"] or "").strip()
    raw_objective = str(plan.get("objective") or "").strip()
    norm_title = raw_title.rstrip(".").strip().casefold()
    norm_objective = raw_objective.rstrip(".").strip().casefold()
    summary_lines: list[str] = []
    if raw_objective and norm_objective != norm_title:
        summary_lines.append(raw_objective)
    if len(chunks) == 1:
        if all_files:
            files_str = ", ".join(f"`{Path(f).name}`" for f in all_files[:5])
            if len(all_files) > 5:
                files_str += f" (+{len(all_files) - 5} more)"
            summary_lines.append(f"**Files:** {files_str}")
    elif chunk_bullets:
        summary_lines.extend(chunk_bullets[:6])

    action_line = f"**Approve Action:** Queues this {len(chunks)}-chunk build in #forge."
    body_text = "\n".join(summary_lines).strip()
    summary_text = f"{body_text}\n\n{action_line}" if body_text else action_line
    target_ch = int(plan.get("origin_thread_id") or plan["origin_channel_id"])

    dec = stage_decision(
        category="forge",
        title=plan["title"].strip()[:100],
        summary=summary_text,
        handler_type="forge_enqueue",
        payload={
            "plan_file": str(plan_file_path),
            "title": plan["title"].strip(),
            "chunk_count": len(chunks),
            "allow_overlap": bool(allow_overlap or plan.get("allow_overlap")),
        },
        channel_id=target_ch,
        db_path=db_path,
        post_to_discord=post_to_discord,
    )
    redirected = bool(dec.get("redirected_to_zero_chat", False))
    return {
        "ok": True,
        "status": "awaiting_approval",
        "requires_approval": True,
        "approval_reasons": reasons,
        "decision_id": dec["decision_id"],
        "plan_file": str(plan_file_path),
        "chunk_count": len(chunks),
        "origin_channel_id": target_ch,
        "channel_id": int(dec.get("channel_id", target_ch)),
        "redirected_to_zero_chat": redirected,
        "routing_note": dec.get("routing_note"),
        "message": (
            "Approval Decision Card routed to #zero-chat (never say Click below in origin channel)"
            if redirected
            else f"Approval Decision Card staged in <#{target_ch}>"
        ),
        "discord_message_id": dec.get("discord_message_id"),
        "turn_action": "end_turn",
    }


def _resolve_active_batch_guard_session_id(sessions: dict) -> str | None:
    """Resolve the active batch_guard session ID if present in `sessions`, else None."""
    try:
        _bg = sys.modules.get("tools.batch_guard") or sys.modules.get("batch_guard")
        if _bg is None:
            try:
                from tools import batch_guard as _bg
            except ImportError:
                import batch_guard as _bg
        agy_pid = _bg._get_agy_ancestor_pid()
        turn_anchor = _bg._get_current_turn_Step_anchor(
            agy_pid=agy_pid,
            in_flight_file=_bg.IN_FLIGHT_TURN_FILE,
        )
        has_conv = _bg._has_conv_id(
            turn_anchor,
            in_flight_file=_bg.IN_FLIGHT_TURN_FILE,
            agy_pid=agy_pid,
        )
        cand_sid = ":".join(str(turn_anchor).split(":")[:2]) if has_conv else str(turn_anchor)
        if cand_sid and cand_sid in sessions:
            return cand_sid
    except Exception:
        pass
    return None


def clear_offload_dispatched(
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    session_id: str | None = None,
) -> bool:
    """Clear offload_dispatched flag in batch_guard_state.json (top-level and sessions) if set."""
    try:
        bs_p = Path(batch_state_path)
        if not bs_p.exists():
            return False
        bs_data = json.loads(bs_p.read_text(encoding="utf-8"))
        if not isinstance(bs_data, dict):
            return False

        changed = False
        if bs_data.get("offload_dispatched"):
            bs_data["offload_dispatched"] = False
            bs_data["offload_kind"] = ""
            changed = True
        elif bs_data.get("offload_kind"):
            bs_data["offload_kind"] = ""
            changed = True

        sessions = bs_data.get("sessions")
        if isinstance(sessions, dict):
            if session_id is not None:
                entry = sessions.get(session_id)
                if isinstance(entry, dict) and entry.get("offload_dispatched"):
                    entry["offload_dispatched"] = False
                    entry["offload_kind"] = ""
                    changed = True
            else:
                resolved_sid = _resolve_active_batch_guard_session_id(sessions)
                if resolved_sid is not None:
                    entry = sessions.get(resolved_sid)
                    if isinstance(entry, dict) and entry.get("offload_dispatched"):
                        entry["offload_dispatched"] = False
                        entry["offload_kind"] = ""
                        changed = True
                else:
                    for entry in sessions.values():
                        if isinstance(entry, dict) and entry.get("offload_dispatched"):
                            entry["offload_dispatched"] = False
                            entry["offload_kind"] = ""
                            changed = True

        if changed:
            payload_text = json.dumps(bs_data)
            tmp_path: str | None = None
            try:
                fd, tmp_path = tempfile.mkstemp(
                    prefix=".batch_guard_state_",
                    suffix=".tmp",
                    dir=str(bs_p.parent),
                )
                with os.fdopen(fd, "w", encoding="utf-8") as tf:
                    tf.write(payload_text)
                os.replace(tmp_path, bs_p)
                tmp_path = None
            except Exception:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except Exception:
                        pass
                bs_p.write_text(payload_text, encoding="utf-8")
            return True
    except Exception:
        pass
    return False


def _is_post_offload_turn_lock_active(
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    session_id: str | None = None,
) -> bool:
    """Return True if FORGE Post-Offload Turn Lock is active in batch_guard_state.json."""
    try:
        bs_p = Path(batch_state_path)
        if not bs_p.exists():
            return False
        bs_data = json.loads(bs_p.read_text(encoding="utf-8"))
        if not isinstance(bs_data, dict):
            return False
        sessions = bs_data.get("sessions")
        if session_id is not None:
            if isinstance(sessions, dict):
                entry = sessions.get(session_id)
                if isinstance(entry, dict):
                    return bool(entry.get("offload_dispatched"))
            return False
        if bs_data.get("offload_dispatched"):
            return True
        if isinstance(sessions, dict):
            for entry in sessions.values():
                if isinstance(entry, dict) and entry.get("offload_dispatched"):
                    return True
    except Exception:
        pass
    return False


def _get_active_repo_builds(
    plan: dict,
    db_path: Path | str = FORGE_DB_PATH,
) -> list[dict]:
    """Return active (queued/running) FORGE builds targeting any of the same resolved repos as `plan`."""
    default_repo = str(Path(str(plan.get("repo") or "/workspace").strip()).resolve())
    planned_repos: set[str] = {default_repo}
    for ch in plan.get("chunks", []):
        if isinstance(ch, dict):
            planned_repos.add(str(Path(str(ch.get("repo") or default_repo).strip()).resolve()))

    active_matches: list[dict] = []
    seen_bids: set[str] = set()
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT b.id AS build_id, b.title AS build_title, b.repo AS build_repo, b.status AS build_status,
                   c.repo AS chunk_repo
            FROM forge_builds b
            LEFT JOIN forge_chunks c ON c.build_id = b.id
            WHERE b.status IN ('queued', 'running')
            """
        ).fetchall()
    for r in rows:
        bid = str(r["build_id"])
        if bid in seen_bids:
            continue
        r_repo = str(Path(str(r["chunk_repo"] or r["build_repo"] or "/workspace").strip()).resolve())
        if r_repo in planned_repos:
            seen_bids.add(bid)
            active_matches.append({
                "build_id": bid,
                "build_title": r["build_title"],
                "repo": r_repo,
                "status": r["build_status"],
            })
    return active_matches


def enqueue_build(
    plan: dict,
    db_path: Path | str = FORGE_DB_PATH,
    post_widget: bool = True,
    allow_overlap: bool = False,
    check_approval_gate: bool = False,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    in_flight_path: Path | str = DATA_DIR / "in_flight_turn.json",
    serialize_repo: bool = False,
) -> dict:
    """Validate and enqueue a multi-chunk FORGE build plan with pre-enqueue target-file overlap deduplication and complexity approval gate."""
    try:
        return _enqueue_build_impl(
            plan=plan,
            db_path=db_path,
            post_widget=post_widget,
            allow_overlap=allow_overlap,
            check_approval_gate=check_approval_gate,
            batch_state_path=batch_state_path,
            in_flight_path=in_flight_path,
            serialize_repo=serialize_repo,
        )
    except BaseException:
        clear_offload_dispatched(batch_state_path)
        raise


def _enqueue_build_impl(
    plan: dict,
    db_path: Path | str = FORGE_DB_PATH,
    post_widget: bool = True,
    allow_overlap: bool = False,
    check_approval_gate: bool = False,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    in_flight_path: Path | str = DATA_DIR / "in_flight_turn.json",
    serialize_repo: bool = False,
) -> dict:
    if isinstance(plan, dict):
        _normalize_forge_plan_in_place(plan, from_enqueue=True)

    valid, reason = validate_forge_plan(plan)
    if not valid:
        raise ValueError(f"Invalid ForgePlan: {reason}")
    if isinstance(plan, dict):
        plan["created_by"] = _resolve_enqueue_spec_author(plan)

    lineage = resolve_retry_lineage(plan, db_path=db_path)
    retry_reason = str(plan.get("retry_reason") or plan.get("what_changed") or "").strip()
    max_requeue_depth = _get_max_silent_requeue_depth()
    if lineage["is_retry"]:
        if not plan.get("override_retry_reason") and len(retry_reason) < 10:
            raise ValueError(
                "Retry plans must state what changed via 'retry_reason' (or 'what_changed') "
                "with at least 10 characters (or set 'override_retry_reason': true)."
            )
        if not plan.get("override_retry_cap") and lineage["requeue_depth"] > max_requeue_depth:
            ledger_block = ""
            if lineage.get("prior_ledger_lines"):
                ledger_block = " Prior attempt ledger:\n" + "\n".join(lineage["prior_ledger_lines"])
            raise ValueError(
                f"Silent auto-requeue cap reached (requeue depth {lineage['requeue_depth']}/{max_requeue_depth} "
                f"for root build '{lineage['root_build_id'] or lineage['parent_build_id']}'). "
                "Human escalation required — present the attempt ledger before retrying "
                "(or set 'override_retry_cap': true after explicit approval)."
                f"{ledger_block}"
            )

    if check_approval_gate:
        needs_approval, gate_reasons = evaluate_plan_approval_gate(
            plan,
            batch_state_path=batch_state_path,
            in_flight_path=in_flight_path,
            db_path=db_path,
        )
        if needs_approval:
            return stage_plan_approval_decision(
                plan,
                reasons=gate_reasons,
                db_path=db_path,
                post_to_discord=post_widget,
                allow_overlap=allow_overlap,
            )

    if not allow_overlap and not plan.get("allow_overlap"):
        overlaps = check_target_file_overlap(plan, db_path=db_path)
        if overlaps:
            ov = overlaps[0]
            raise ValueError(
                f"Target file overlap detected: '{ov['file']}' is already queued/running in build "
                f"'{ov['build_id']}' ({ov['build_title']} / {ov['chunk_title']}). "
                "Wait for the active build to complete or pass allow_overlap=True."
            )

    active_repo_builds = _get_active_repo_builds(plan, db_path=db_path)
    if serialize_repo or plan.get("serialize_repo"):
        plan["serialize_repo"] = True

    now = time.time()
    slug = re.sub(r"[^a-z0-9]+", "-", plan["title"].lower()).strip("-")[:18] or "build"
    build_id = plan.get("id") or f"fg-{int(now)}-{slug}"
    touches_core = 1 if _detect_touches_core_bridge(plan) else 0
    default_repo = str(plan.get("repo") or "/workspace").strip()
    objective = str(plan.get("objective") or plan["title"]).strip()
    build_shared_ctx = _normalize_shared_context(plan.get("shared_context"))
    norm_fact_sheet = _normalize_shared_context(
        plan.get("context_fact_sheet")
        or plan.get("shared_context")
        or plan.get("facts")
        or plan.get("invariants")
        or ([objective] if objective else [])
    )

    raw_pb = plan.get("propagate_branches") or []
    norm_pb = [str(b).strip() for b in raw_pb if isinstance(b, str) and str(b).strip()]

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, origin_conv_id,
                fact_sheet_json, shared_context_json, propagate_branches_json, plan_json,
                retry_of_build_id, retry_root_build_id, retry_reason, requeue_depth,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
            """,
            (
                build_id,
                plan["title"].strip(),
                objective,
                default_repo,
                int(plan.get("tier") or (3 if len(plan["chunks"]) > 1 else 2)),
                touches_core,
                int(plan["origin_channel_id"]),
                int(plan["origin_thread_id"]) if plan.get("origin_thread_id") else None,
                plan.get("origin_conv_id"),
                json.dumps(norm_fact_sheet),
                json.dumps(build_shared_ctx),
                json.dumps(norm_pb),
                json.dumps(plan, default=str),
                lineage["parent_build_id"],
                lineage["root_build_id"],
                retry_reason if lineage["is_retry"] else "",
                int(lineage["requeue_depth"]),
                now,
                now,
            ),
        )

        for idx, ch in enumerate(plan["chunks"]):
            chunk_id = f"{build_id}-c{idx}"
            ch_repo = str(ch.get("repo") or default_repo).strip()
            t_files = [
                nf
                for nf in (_normalize_repo_target_file(ch_repo, f) for f in _normalize_file_list(ch.get("target_files", [])))
                if nf
            ]
            t_symbols = _normalize_target_symbols(ch.get("target_symbols"))
            ch_shared_ctx = _normalize_shared_context(ch.get("shared_context"))
            p_files = [
                nf
                for nf in (_normalize_repo_target_file(ch_repo, f) for f in _normalize_file_list(ch.get("prohibited_files", [])))
                if nf
            ]
            v_cmd = str(ch.get("verification_cmd") or "").strip()
            ch_target_branch = str(
                ch.get("target_branch") or ch.get("branch") or plan.get("target_branch") or plan.get("branch") or ""
            ).strip()
            raw_deps = ch.get("depends_on") or []
            norm_deps = [int(d) for d in raw_deps if str(d).isdigit() and 0 <= int(d) < len(plan["chunks"])] if isinstance(raw_deps, (list, tuple, set)) else []
            conn.execute(
                """
                INSERT INTO forge_chunks (
                    id, build_id, chunk_index, title, repo, worker_model,
                    target_files_json, target_symbols_json, shared_context_json,
                    prohibited_files_json, depends_on_json, instructions, verification_cmd, target_branch, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    chunk_id,
                    build_id,
                    idx,
                    ch["title"].strip(),
                    ch_repo,
                    normalize_worker_model(ch.get("worker_model")),
                    json.dumps(t_files),
                    json.dumps(t_symbols),
                    json.dumps(ch_shared_ctx),
                    json.dumps(p_files),
                    json.dumps(norm_deps),
                    ch["instructions"].strip(),
                    v_cmd,
                    ch_target_branch,
                ),
            )

    msg_id = None
    if post_widget:
        msg_id = post_or_update_build_widget(build_id, db_path=db_path)
        sync_forge_channel_header(db_path=db_path)

    # Immediately trigger background worker if enqueued against production forge.db
    if Path(db_path).resolve() == FORGE_DB_PATH.resolve():
        try:
            forge_supervisor.maybe_spawn_next_build_worker()
        except Exception:
            pass

    # Best-effort auto-cleanup of Discord PR notification cards if this build responds to a PR
    if not os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("FORGE_TEST_CLEANUP_PR"):
        try:
            search_parts = [
                str(plan.get("title") or ""),
                str(plan.get("objective") or ""),
                str(plan.get("repo") or ""),
            ]
            for ch in plan.get("chunks", []):
                search_parts.append(str(ch.get("instructions") or ""))
                search_parts.append(str(ch.get("title") or ""))
                search_parts.append(str(ch.get("repo") or ""))
            search_text = " ".join(search_parts)

            pr_nums: set[int] = set()
            for pat in (r"#(\d+)", r"pull/(\d+)", r"(?i)\bpr\s+#?(\d+)\b"):
                for m in re.finditer(pat, search_text):
                    try:
                        val = int(m.group(1))
                        if 0 < val < 100_000_000:
                            pr_nums.add(val)
                    except (ValueError, TypeError):
                        pass

            if pr_nums:
                repo_candidates: set[str] = set()
                default_repo_clean = str(plan.get("repo") or "").strip()
                if default_repo_clean and "/" in default_repo_clean and not default_repo_clean.startswith("/"):
                    repo_candidates.add(default_repo_clean.lower())

                for ch in plan.get("chunks", []):
                    ch_repo = str(ch.get("repo") or "").strip()
                    if ch_repo and "/" in ch_repo and not ch_repo.startswith("/"):
                        repo_candidates.add(ch_repo.lower())

                for pat in (
                    r"\b(azylman/[A-Za-z0-9_.-]+)\b",
                    r"\b(mcarmody/[A-Za-z0-9_.-]+)\b",
                    r"\b(arcane103/[A-Za-z0-9_.-]+)\b",
                    r"\b(brockventures/[A-Za-z0-9_.-]+)\b",
                    r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)",
                ):
                    for m in re.finditer(pat, search_text, re.IGNORECASE):
                        repo_candidates.add(m.group(1).lower().rstrip(".git"))

                from tools.gh_pr_watcher import cleanup_pr_notifications
                for num in pr_nums:
                    if repo_candidates:
                        for r in repo_candidates:
                            cleanup_pr_notifications(repo=r, pr_number=num)
                    else:
                        cleanup_pr_notifications(repo=None, pr_number=num)
        except Exception:
            pass

    return {
        "ok": True,
        "build_id": build_id,
        "chunk_count": len(plan["chunks"]),
        "forge_channel_id": FORGE_CHANNEL_ID,
        "forge_message_id": msg_id,
        "active_repo_builds": [b["build_id"] for b in active_repo_builds],
        "turn_action": "end_turn",
    }


def format_chunk_prompt(
    build_id: str,
    chunk_index: int,
    db_path: Path | str = FORGE_DB_PATH,
    worktree_dir: Optional[str] = None,
) -> str:
    """Synthesize the bounded, high-signal prompt for a FORGE chunk worker with Turn-0 symbol hydration."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            raise ValueError(f"Build {build_id} not found")
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()
        parent_build_id = str(_row_get(build, "retry_of_build_id", "") or "").strip()
        parent_ledger_lines = _get_parent_failed_chunk_ledger_lines(conn, parent_build_id) if parent_build_id else []

    target_chunk = next((c for c in chunks if c["chunk_index"] == chunk_index), None)
    if not target_chunk:
        raise ValueError(f"Chunk index {chunk_index} not found in build {build_id}")

    prior_chunks = [c for c in chunks if c["chunk_index"] < chunk_index]
    upcoming_chunks = [c for c in chunks if c["chunk_index"] > chunk_index]
    fact_sheet = _deduplicate_fact_sheet_against_instructions(
        _normalize_shared_context(json.loads(build["fact_sheet_json"] or "[]")),
        target_chunk["instructions"] or "",
    )
    build_shared_ctx = _normalize_shared_context(
        json.loads(build["shared_context_json"] or "[]") if "shared_context_json" in build.keys() else []
    )
    target_files = _normalize_file_list(json.loads(target_chunk["target_files_json"] or "[]"))
    target_symbols = _normalize_target_symbols(
        json.loads(target_chunk["target_symbols_json"] or "[]") if "target_symbols_json" in target_chunk.keys() else []
    )
    chunk_shared_ctx = _normalize_shared_context(
        json.loads(target_chunk["shared_context_json"] or "[]") if "shared_context_json" in target_chunk.keys() else []
    )
    prohibited_files = _normalize_file_list(json.loads(target_chunk["prohibited_files_json"] or "[]"))

    effective_repo = (target_chunk["repo"] if "repo" in target_chunk.keys() and target_chunk["repo"] else build["repo"]) or "/workspace"
    wt_str = worktree_dir or effective_repo
    wt_path = Path(wt_str)
    objective_text = (build["objective"] if "objective" in build.keys() and build["objective"] else build["title"]).strip()
    effective_v_cmd = (target_chunk["verification_cmd"] or "").strip() or build_default_verification_cmd(target_files, wt_path)
    repo_verify_cmd = detect_repo_verification_script(wt_path if wt_path.exists() else Path(effective_repo))
    if repo_verify_cmd and "scripts/verify.sh" not in effective_v_cmd:
        if effective_v_cmd and effective_v_cmd != "true":
            effective_v_cmd = f"{effective_v_cmd} && {repo_verify_cmd}"
        else:
            effective_v_cmd = repo_verify_cmd

    lines = [
        f"# [FORGE WORKER EXECUTION CONTRACT — BUILD `{build_id}` / CHUNK {chunk_index + 1} OF {len(chunks)}]",
        f"**Build Title:** {build['title']}",
        f"**Overall Build Objective (Why):** {objective_text}",
        f"**Target Repository:** `{effective_repo}`",
        f"**Isolated Working Directory:** `{wt_str}`",
    ]
    retry_reason_text = str(_row_get(build, "retry_reason", "") or "").strip()
    if retry_reason_text:
        lines.append(f"**Retry Rationale (What Changed):** {retry_reason_text}")
    lines.extend([
        "",
        "## 1. Architectural Context Fact Sheet (From Lead Orchestrator)",
    ])
    for fact in fact_sheet:
        lines.append(f"- {fact}")

    combined_shared = list(build_shared_ctx) + [x for x in chunk_shared_ctx if x not in build_shared_ctx]
    if combined_shared:
        lines.append("\n### Shared Context & Code Exemplars:")
        for snippet in combined_shared:
            lines.append(f"- {snippet}")

    lines.append("\n## 2. Completed Chunks Ledger (Already Landed)")
    if not prior_chunks:
        lines.append("- *(Chunk 1 of build — no prior chunks)*")
    else:
        for pc in prior_chunks:
            pr_str = f"PR #{pc['pr_number']}" if pc["pr_number"] else "staged"
            diff_str = f" (`{pc['diff_stat']}`)" if pc["diff_stat"] else ""
            lines.append(f"- ✅ **Chunk {pc['chunk_index'] + 1} ({pc['title']}):** {pr_str}{diff_str}")

    lines.append(f"\n## 3. Active Chunk Specification (Chunk {chunk_index + 1}: {target_chunk['title']})")
    lines.append(f"- **Allowed Target Files:** `{', '.join(target_files)}`")
    if target_symbols:
        lines.append(f"- **Target Symbols:** `{', '.join(target_symbols)}`")
    if prohibited_files:
        lines.append(f"- **Prohibited Files (DO NOT MODIFY):** `{', '.join(prohibited_files)}`")
    lines.append(f"- **Mandatory Verification Gate:** `{effective_v_cmd}`")
    if "--staged" in effective_v_cmd:
        stage_targets = " ".join(target_files) if target_files else "<target_files>"
        lines.append(
            f"- **Staged Verification Note:** Stage your modified target files (`git add {stage_targets}`) and run formatting/lint checks before finishing so `--staged` checks verify your edits."
        )

    # Pre-hydrate target_symbols AST/line-slice snippets + instruction-referenced line windows so Flash workers skip discovery reads
    hydrated_blocks: list[str] = []
    search_roots = [wt_path]
    if Path(effective_repo).resolve() != wt_path.resolve():
        search_roots.append(Path(effective_repo))
    for sym in target_symbols:
        sym_str = str(sym).strip()
        if not sym_str:
            continue
        # Support optional "path/to/file.py:symbol_name" or "path/to/file.py:1980-2020" or search across target_files
        if ":" in sym_str and not sym_str.startswith(":"):
            first_part, rest_part = sym_str.split(":", 1)
            if first_part.endswith((".py", ".md", ".js", ".ts", ".json", ".sql", ".sh")) or "/" in first_part:
                f_hint, s_name = first_part, rest_part
                cand_files = [f_hint.strip()]
            else:
                s_name = sym_str
                cand_files = list(target_files)
        else:
            s_name = sym_str
            cand_files = list(target_files)
        for rel_f in cand_files:
            snippet = ""
            for root in search_roots:
                cand_p = (root / rel_f).resolve()
                if cand_p.exists():
                    snippet = extract_symbol_snippet(cand_p, s_name)
                    if snippet:
                        hydrated_blocks.append(f"#### `{rel_f}` — `{s_name}`\n```python\n{snippet}\n```")
                        break
            if snippet:
                break

    auto_line_blocks = _extract_instruction_line_slices(
        target_chunk["instructions"] or "",
        target_files,
        search_roots,
        hydrated_blocks,
    )
    hydrated_blocks.extend(auto_line_blocks)
    if hydrated_blocks:
        lines.append("\n### Pre-Hydrated Target Symbol Slices (Turn-0 Fast-Path Context):")
        lines.extend(hydrated_blocks)

    if worktree_dir and wt_path.exists() and (wt_path / ".git").exists():
        try:
            st_proc = subprocess.run(
                ["git", "status", "--short"],
                cwd=str(wt_path),
                capture_output=True,
                text=True,
                timeout=10,
            )
            status_short = st_proc.stdout.strip()
            if status_short:
                df_proc = subprocess.run(
                    ["git", "diff", "--stat"],
                    cwd=str(wt_path),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                diff_stat_str = df_proc.stdout.strip()
                resume_preview = status_short
                if diff_stat_str:
                    resume_preview = f"{status_short}\n\n{diff_stat_str}"
                lines.append("\n### 🔄 Worktree Resume State (Preserved From Previous Attempt):")
                lines.append(
                    "This worktree already contains uncommitted edits from the previous attempt:\n"
                    f"```text\n{resume_preview[-1200:]}\n```\n"
                    "**RESUME DIRECTIVE:** Do NOT redo completed edits from scratch. Inspect `git diff` / `git status` "
                    f"and run `{effective_v_cmd}` first, then finish only remaining unverified items or failing tests."
                )
        except Exception:
            pass

    lines.append("\n### Implementation Instructions:")
    lines.append(target_chunk["instructions"])

    if parent_ledger_lines:
        lines.append("\n### Prior Build Attempt Ledger (Inherited From Parent Retry):")
        lines.extend(parent_ledger_lines)

    attempt_ledger = _parse_json_value(_row_get(target_chunk, "attempt_ledger_json"), [])
    if isinstance(attempt_ledger, list) and attempt_ledger:
        ledger_lines = format_attempt_ledger_lines(attempt_ledger)
        if ledger_lines:
            lines.append("\n### Prior Attempt Ledger (What Changed -> What Failed):")
            lines.extend(ledger_lines)

    if target_chunk["last_error"]:
        lines.append("\n### ⚠️ Previous Attempt Failure Traceback (Fix This Root Cause):")
        lines.append(f"```text\n{target_chunk['last_error'][-1500:]}\n```")

    lines.append("\n## 4. Remaining Chunks Boundary Guard")
    if not upcoming_chunks:
        lines.append("- *(This is the final chunk of the build.)*")
    else:
        lines.append("DO NOT implement the following upcoming chunks in this turn (listed strictly for boundary awareness):")
        for uc in upcoming_chunks:
            lines.append(f"- ⏳ Chunk {uc['chunk_index'] + 1}: {uc['title']}")

    lines.append(
        "\n## 5. Mandatory Execution Discipline\n"
        f"1. Operate strictly inside `{wt_str}`.\n"
        "2. Implement ONLY the Active Chunk Specification and its unit tests.\n"
        f"3. Run `{effective_v_cmd}` until it exits 0.\n"
        "4. Output a concise summary of changes and stop immediately.\n"
        "5. If you spot an unrelated bug outside your chunk scope, do NOT expand scope — file it via "
        "`python3 /workspace/tools/papercuts.py file --title ... --repo ... --files ... --symptom ... --evidence ... --filed-by forge-worker`."
    )
    return "\n".join(lines)


def _is_comment_or_blank_line(text: str, is_markdown: bool = False) -> bool:
    """Return True if `text` is an empty line or a full-line comment."""
    stripped = text.strip()
    if not stripped:
        return True
    if is_markdown:
        return stripped.startswith("<!--") or stripped.endswith("-->")
    if stripped.startswith(("#", "//", "/*", "*/", "*", "--", "<!--", ";")):
        return True
    if stripped in ('"""', "'''", '"""#', '""" #'):
        return True
    return False


def grade_chunk_diff_blind(
    worktree_dir: Path | str,
    target_files: Optional[list[str]] = None,
    require_changes: bool = False,
) -> tuple[bool, str]:
    """Inspect raw git diff in worktree_dir, rejecting merge conflicts, debugger traps, or comment-only diffs."""
    wt = Path(worktree_dir).resolve()
    if not wt.exists():
        return False, f"Worktree directory does not exist: {wt}"

    # Auto-index untracked files with intent-to-add so raw git diff HEAD sees them
    st_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(wt),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if st_proc.returncode == 0 and "??" in st_proc.stdout:
        subprocess.run(["git", "add", "-N", "."], cwd=str(wt), capture_output=True, timeout=15)

    cmd = ["git", "diff", "HEAD"]
    if target_files:
        clean_targets: list[str] = []
        for tf in target_files:
            tf_str = str(tf).strip()
            if tf_str.startswith(str(wt)):
                tf_str = os.path.relpath(tf_str, str(wt))
            while tf_str.startswith("./"):
                tf_str = tf_str[2:]
            if tf_str:
                clean_targets.append(tf_str)
        if clean_targets:
            cmd.extend(["--"] + clean_targets)

    diff_proc = subprocess.run(
        cmd,
        cwd=str(wt),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if diff_proc.returncode != 0:
        fallback_cmd = [c for c in cmd if c != "HEAD"]
        diff_proc = subprocess.run(
            fallback_cmd,
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if diff_proc.returncode != 0:
            return False, f"git diff failed: {diff_proc.stderr.strip()}"

    diff_text = diff_proc.stdout
    diff_lines = diff_text.splitlines()

    delta_lines: list[tuple[str, str]] = []  # (line, current_file)
    current_file = ""

    for line in diff_lines:
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                current_file = parts[3].lstrip("b/")
            continue

        is_added = line.startswith("+") and not line.startswith("+++")
        is_removed = line.startswith("-") and not line.startswith("---")
        is_binary = line.startswith("Binary files ") and "differ" in line

        if is_added:
            content = line[1:]
            if "<<<<<<< " in content or ">>>>>>> " in content:
                marker = "<<<<<<< " if "<<<<<<< " in content else ">>>>>>> "
                return False, f"Diff contains merge conflict marker '{marker.strip()}' in added line: {content.strip()[:80]}"
            if re.search(r"\bbreakpoint\s*\(", content):
                return False, f"Diff contains interactive debugger trap 'breakpoint()' in added line: {content.strip()[:80]}"
            if re.search(r"\bpdb\.set_trace\s*\(", content):
                return False, f"Diff contains interactive debugger trap 'pdb.set_trace()' in added line: {content.strip()[:80]}"

        if is_added or is_removed or is_binary:
            delta_lines.append((line, current_file))

    if require_changes:
        if not delta_lines:
            scope_desc = f" in target_files ({', '.join(target_files)})" if target_files else ""
            return False, f"Worker produced zero file changes{scope_desc} (git diff is empty)."

        all_comments_or_blank = True
        for d_line, c_file in delta_lines:
            text = d_line[1:]
            is_md_txt = c_file.lower().endswith((".md", ".markdown", ".rst", ".txt"))
            if not _is_comment_or_blank_line(text, is_markdown=is_md_txt):
                all_comments_or_blank = False
                break

        if all_comments_or_blank:
            return False, "Diff contains only comments or blank lines (no substantive changes)."

    return True, "Diff grading passed clean."


def preflight_check_verification_cmd(
    verification_cmd: Optional[str],
    worktree_dir: Path | str,
    target_files: Optional[list[str]] = None,
) -> tuple[bool, str]:
    """Scan `verification_cmd` for explicit python/sh/bash `.py`/`.sh` script args and fail fast if missing."""
    cmd = (verification_cmd or "").strip()
    if not cmd:
        return True, ""

    is_slow_cmd, reason = is_slow_benchmark_or_backtest_verification_cmd(cmd)
    if is_slow_cmd:
        return (
            False,
            f"[NON_RETRYABLE_SPEC_ERROR] Slow benchmark/backtest/feedback-study script in verification_cmd ({reason}); "
            "use fast unit tests for chunk verification and offload multi-year sweeps to Modal or detached jobs.",
        )

    wt = Path(worktree_dir).resolve()
    target_norm: set[str] = set()
    target_resolved: set[Path] = set()
    for tf in (target_files or []):
        nf = str(tf or "").strip().replace("\\", "/")
        while nf.startswith("./"):
            nf = nf[2:]
        if nf:
            target_norm.add(nf)
            try:
                target_resolved.add((wt / nf).resolve())
            except Exception:
                pass

    import shlex

    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except Exception:
        tokens = cmd.split()

    separators = {";", "&&", "||", "&", "|", "\n", "(", ")"}
    cwd_stack: list[Path] = [wt]
    idx = 0
    n = len(tokens)

    while idx < n:
        tok = tokens[idx]
        if tok == "(":
            cwd_stack.append(cwd_stack[-1])
            idx += 1
            continue
        if tok == ")":
            if len(cwd_stack) > 1:
                cwd_stack.pop()
            idx += 1
            continue
        if tok in separators:
            idx += 1
            continue

        seg: list[str] = []
        while idx < n and tokens[idx] not in separators:
            seg.append(tokens[idx])
            idx += 1

        if not seg:
            continue

        pos = 0
        while pos < len(seg):
            t = seg[pos]
            if Path(t).name == "env":
                pos += 1
                continue
            if "=" in t and not t.startswith("-") and not t.startswith("/"):
                pos += 1
                continue
            break
        if pos >= len(seg):
            continue

        cmd_tok = seg[pos]
        cmd_base = Path(cmd_tok).name.lower()

        if cmd_base == "cd" and pos + 1 < len(seg):
            dest = seg[pos + 1]
            if not any(ch in dest for ch in ("$", "*", "?", "{", "~", "`")):
                try:
                    new_cwd = (cwd_stack[-1] / dest).resolve() if not Path(dest).is_absolute() else Path(dest).resolve()
                    if new_cwd.is_dir():
                        cwd_stack[-1] = new_cwd
                except Exception:
                    pass
            continue

        is_py = cmd_base in ("python", "python3") or cmd_base.startswith("python3.")
        is_sh = cmd_base in ("sh", "bash")
        if not (is_py or is_sh):
            continue

        skip_next = False
        for arg in seg[pos + 1 :]:
            if not arg:
                continue
            if skip_next:
                skip_next = False
                continue
            if arg.startswith("-") or (is_sh and arg == "+o"):
                if arg == "--":
                    continue
                if arg in ("-c", "-m", "--command") or arg.startswith(("-c", "-m")):
                    break
                if not arg.startswith("--") and not arg.startswith("+"):
                    flags = arg[1:]
                    if "c" in flags or (is_py and "m" in flags):
                        break
                if (is_py and arg in ("-W", "-X", "--check-hash-based-pycs")) or (is_sh and arg in ("-o", "+o")):
                    skip_next = True
                continue

            if arg.lower().endswith((".py", ".sh")):
                if any(ch in arg for ch in ("$", "*", "?", "{", "~", "`")):
                    break
                arg_norm = arg.replace("\\", "/")
                while arg_norm.startswith("./"):
                    arg_norm = arg_norm[2:]

                cur_cwd = cwd_stack[-1]
                exists_on_disk = False
                for cp in (Path(arg), wt / arg, cur_cwd / arg):
                    try:
                        if cp.exists():
                            exists_on_disk = True
                            break
                    except Exception:
                        pass

                in_targets = arg_norm in target_norm
                if not in_targets:
                    try:
                        resolved_arg = (cur_cwd / arg).resolve() if not Path(arg).is_absolute() else Path(arg).resolve()
                        if resolved_arg in target_resolved:
                            in_targets = True
                        else:
                            rel_from_wt = resolved_arg.relative_to(wt).as_posix()
                            if rel_from_wt in target_norm:
                                in_targets = True
                    except Exception:
                        pass

                if not exists_on_disk and not in_targets:
                    return False, f"[NON_RETRYABLE_SPEC_ERROR] Verification script not found: {arg}"
            break

    return True, ""


def is_non_retryable_chunk_failure(
    err_out: str,
    worker_exc: Optional[Exception] = None,
) -> tuple[bool, str]:
    """Return (True, reason) when a chunk failure is deterministic and should trip the retry circuit breaker."""
    msg = err_out or ""
    if "[NON_RETRYABLE_SPEC_ERROR]" in msg:
        return True, "non-retryable spec error in verification command"
    if "[NON_RETRYABLE_READONLY_MOUNT]" in msg:
        return True, "read-only filesystem or bind-mounted path blocked merge-back"
    if "Verification command timed out after" in msg:
        return True, "verification command timed out"
    if "Worktree directory does not exist:" in msg:
        return True, "worktree directory missing"
    if "Verification command failed (exit 127):" in msg:
        return True, "verification command binary or script not found (exit 127)"
    return False, ""


def extract_failure_signatures(err_out: str) -> list[str]:
    """Extract deduplicated, sorted failure signatures from verification or worker error output."""
    text = str(err_out or "").strip()
    if not text:
        return []

    sigs: set[str] = set()
    current_eslint_file: Optional[str] = None
    pending_ruff_rule: Optional[str] = None

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            pending_ruff_rule = None
            continue

        # pytest short summary: "FAILED tests/test_x.py::test_y - AssertionError: ..."
        m = re.match(r"^FAILED\s+([^\s]+)", stripped)
        if m:
            nodeid = m.group(1).rstrip(":")
            sigs.add(f"pytest:{nodeid}")
            pending_ruff_rule = None
            continue

        # pytest verbose line: "tests/test_x.py::test_y FAILED [ 50%]"
        m = re.match(r"^([^\s]+::[^\s]+)\s+FAILED\b", stripped)
        if m:
            sigs.add(f"pytest:{m.group(1)}")
            pending_ruff_rule = None
            continue

        # unittest: "FAIL: test_foo (pkg.mod.TestCls)" or "ERROR: test_bar (pkg.mod.TestCls)"
        m = re.match(r"^(?:FAIL|ERROR):\s+([A-Za-z_][\w.]*\s+\([^)]+\)|test_[\w.]+)\s*$", stripped)
        if m:
            norm_ut = re.sub(r"\s+", " ", m.group(1)).strip()
            sigs.add(f"unittest:{norm_ut}")
            pending_ruff_rule = None
            continue

        # Go test: "--- FAIL: TestSomething (0.01s)"
        m = re.match(r"^---\s*FAIL:\s+([^\s]+)", stripped)
        if m:
            sigs.add(f"go:{m.group(1)}")
            pending_ruff_rule = None
            continue

        # mypy: "path/to/file.py:12: error: ...  [assignment]"
        m = re.match(r"^([^\s:]+\.py):\d+(?::\d+)?:\s*error:.*\[([a-z0-9-]+)\]\s*$", stripped)
        if m:
            sigs.add(f"mypy:{m.group(1)}:{m.group(2)}")
            pending_ruff_rule = None
            continue

        # ruff / flake8 single-line: "path/to/file.py:12:5: F401 ..."
        m = re.match(r"^([^\s:]+\.py):\d+(?::\d+)?:\s*([A-Z]{1,4}\d{3,4})\b", stripped)
        if m:
            sigs.add(f"lint:{m.group(1)}:{m.group(2)}")
            pending_ruff_rule = None
            continue

        # ruff modern multi-line format: "F401 [*] ..." followed by "--> path/to/file.py:12:5"
        m = re.match(r"^([A-Z]{1,4}\d{3,4})\s+(?:\[\*\]\s+)?\S", stripped)
        if m:
            pending_ruff_rule = m.group(1)
            continue
        if pending_ruff_rule:
            m = re.match(r"^-->\s+([^\s:]+\.py):\d+(?::\d+)?", stripped)
            if m:
                sigs.add(f"lint:{m.group(1)}:{pending_ruff_rule}")
                pending_ruff_rule = None
                continue
            pending_ruff_rule = None

        # eslint single-line compact: "src/app.ts: line 12, col 5, Error - ... (no-unused-vars)"
        m = re.match(
            r"^([^\s:]+\.(?:[jt]sx?|mjs|cjs)):\s*line\s+\d+,\s*col\s+\d+,\s*Error\b.*\(([@a-z0-9_/-]+)\)\s*$",
            stripped,
        )
        if m:
            sigs.add(f"eslint:{m.group(1)}:{m.group(2)}")
            continue

        # eslint single-line unix: "src/app.ts:12:5: error ... @typescript-eslint/no-unused-vars"
        m = re.match(
            r"^([^\s:]+\.(?:[jt]sx?|mjs|cjs)):\d+(?::\d+)?:\s*error\b.*?\s([@a-z0-9_/-]+)\s*$",
            stripped,
        )
        if m:
            sigs.add(f"eslint:{m.group(1)}:{m.group(2)}")
            continue

        # eslint stylish file header + indented rule line
        if re.fullmatch(r"[^\s]+\.(?:[jt]sx?|mjs|cjs)", stripped):
            current_eslint_file = stripped
            continue
        if current_eslint_file:
            m = re.match(r"^\d+:\d+\s+error\s+.+?\s+([@a-z0-9_/-]+)\s*$", stripped)
            if m:
                sigs.add(f"eslint:{current_eslint_file}:{m.group(1)}")
                continue

    if not sigs:
        concise = _extract_concise_error_line(text)
        if concise:
            norm = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", concise)
            norm = re.sub(r"(?<=[\w./-])(?::\d+){1,2}\b", ":<line>", norm)
            norm = re.sub(r"\bline\s+\d+\b", "line <line>", norm, flags=re.IGNORECASE)
            norm = re.sub(r"\s+", " ", norm).strip()[:160]
            if norm:
                sigs.add(f"err:{norm}")

    return sorted(sigs)


def build_attempt_ledger_entry(
    attempt: int,
    model: str,
    diff_stat: str,
    err_out: str,
    signatures: Optional[list[str]] = None,
    outcome: str = "failed",
) -> dict:
    """Build a compact per-pass attempt ledger record for storage and prompt/envelope rendering."""
    sigs = list(signatures) if signatures is not None else extract_failure_signatures(err_out)
    changed = _compact_diff_stat(diff_stat) or "no file diff"
    concise = _extract_concise_error_line(err_out)
    if not concise and err_out:
        concise = " ".join(str(err_out).split())
    if len(concise) > 200:
        concise = concise[:197] + "..."
    return {
        "attempt": int(attempt),
        "model": str(model or ""),
        "changed": changed,
        "failed": concise,
        "signatures": sigs,
        "outcome": str(outcome or "failed"),
    }


def format_attempt_ledger_lines(ledger: list[dict]) -> list[str]:
    """Render one compact markdown bullet line per attempt ledger entry."""
    lines: list[str] = []
    for entry in ledger or []:
        if not isinstance(entry, dict):
            continue
        attempt_num = entry.get("attempt", "?")
        model = str(entry.get("model") or "unknown").strip()
        changed = str(entry.get("changed") or "no file diff").strip()
        failed = str(entry.get("failed") or "").strip()
        sigs = entry.get("signatures") or []
        if not failed and sigs:
            failed = ", ".join(str(s) for s in sigs[:3])
        if not failed:
            failed = str(entry.get("outcome") or "failed").strip()
        lines.append(f"- Pass {attempt_num} (`{model}`): changed `{changed}` -> failed: {failed}")
    return lines


def detect_attempt_regression_or_stall(ledger: list[dict]) -> tuple[bool, str]:
    """Detect A->B->A regressions, failure-set expansions, or zero-progress/non-shrinking stalls."""
    failed_entries = [
        e for e in (ledger or []) if isinstance(e, dict) and str(e.get("outcome") or "failed").lower() != "passed"
    ]
    if len(failed_entries) < 2:
        return False, ""

    sig_sets = [
        {str(s).strip() for s in (e.get("signatures") or []) if str(s).strip()}
        for e in failed_entries
    ]
    curr_set = sig_sets[-1]
    prev_set = sig_sets[-2]

    # (a) A->B->A regression: a signature seen earlier disappeared in a middle attempt and reappeared now
    if len(sig_sets) >= 3 and curr_set:
        reappeared: list[str] = []
        for sig in sorted(curr_set):
            if sig in prev_set:
                continue
            seen_before = False
            disappeared_after = False
            for hist_set in sig_sets[:-1]:
                if sig in hist_set:
                    seen_before = True
                elif seen_before:
                    disappeared_after = True
                    break
            if disappeared_after:
                reappeared.append(sig)
        if reappeared:
            return True, f"A->B->A regression: previously resolved failure(s) reappeared ({', '.join(reappeared[:3])})"

    # (b) Strict superset expansion: latest attempt kept all prior failures and introduced new ones
    if prev_set and prev_set < curr_set:
        added = sorted(curr_set - prev_set)
        return (
            True,
            f"regression expansion: failure set grew from {len(prev_set)} to {len(curr_set)} (new: {', '.join(added[:3])})",
        )

    # (c) Zero-progress stall: identical non-empty signatures AND identical changed diff summary
    if curr_set and curr_set == prev_set:
        curr_changed = str(failed_entries[-1].get("changed") or "").strip()
        prev_changed = str(failed_entries[-2].get("changed") or "").strip()
        if curr_changed == prev_changed:
            return (
                True,
                f"zero-progress stall: identical failure signature(s) ({', '.join(sorted(curr_set)[:3])}) "
                f"with unchanged diff ({curr_changed or 'no file diff'}) across consecutive attempts",
            )

    # (d) 3+ consecutive attempts failed without open signature count shrinking
    if len(sig_sets) >= 3:
        c1, c2, c3 = len(sig_sets[-3]), len(sig_sets[-2]), len(sig_sets[-1])
        if c3 >= c2 >= c1 > 0:
            return (
                True,
                f"stall across 3 consecutive attempts: open failure count did not shrink ({c1} -> {c2} -> {c3})",
            )

    return False, ""


def _append_chunk_attempt_ledger(conn: sqlite3.Connection, chunk_id: str, entry: dict) -> list[dict]:
    """Append an attempt ledger entry to forge_chunks.attempt_ledger_json and return the updated list."""
    row = conn.execute("SELECT attempt_ledger_json FROM forge_chunks WHERE id = ?", (chunk_id,)).fetchone()
    existing = _parse_json_value(_row_get(row, "attempt_ledger_json") if row else "[]", [])
    ledger = list(existing) if isinstance(existing, list) else []
    ledger.append(entry)
    conn.execute(
        "UPDATE forge_chunks SET attempt_ledger_json = ? WHERE id = ?",
        (json.dumps(ledger, default=str), chunk_id),
    )
    return ledger


def _try_autofix_python_lint_format(
    worktree_dir: Path,
    changed_files: list[str],
    prohibited_files: Optional[list[str]],
    verify_output: str,
    effective_cmd: str,
) -> bool:
    """Attempt one-shot safe ruff check --fix and ruff format on changed Python files.

    Never passes --unsafe-fixes, never touches prohibited files, and skips ruff version-pin errors.
    Returns True if at least one file was modified on disk.
    """
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return False

    out_text = verify_output or ""
    lower_out = out_text.lower()
    if "does not match the pin" in lower_out:
        return False

    is_ruff_failure = (
        "would be reformatted" in lower_out
        or "[ruff]" in lower_out
        or bool(re.search(r"\.py:\d+:\d+:\s*[A-Z]{1,4}\d{3,4}\b", out_text))
        or bool(re.search(r"(?:^|\n)\s*[A-Z]{1,4}\d{3,4}\s+\[\*\]", out_text))
        or ("ruff" in lower_out and bool(re.search(r"\b[A-Z]{1,4}\d{3,4}\b", out_text)))
    )
    if not is_ruff_failure:
        return False

    wt = Path(worktree_dir)
    wt_resolved = wt.resolve()
    prohibited_set = {str(p).strip().lstrip("./") for p in (prohibited_files or []) if str(p).strip()}

    py_files: list[str] = []
    for raw_f in changed_files or []:
        rel = str(raw_f).strip().lstrip("./")
        if not rel or not rel.endswith(".py") or rel in prohibited_set:
            continue
        candidate = wt / rel
        try:
            cand_resolved = candidate.resolve()
            if not cand_resolved.is_file():
                continue
            cand_resolved.relative_to(wt_resolved)
        except Exception:
            continue
        if rel not in py_files:
            py_files.append(rel)

    if not py_files:
        return False

    before_bytes: dict[str, bytes] = {}
    for rel in py_files:
        try:
            before_bytes[rel] = (wt / rel).read_bytes()
        except Exception:
            continue
    py_files = [rel for rel in py_files if rel in before_bytes]
    if not py_files:
        return False

    previously_staged: set[str] = set()
    try:
        staged_proc = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if staged_proc.returncode == 0:
            previously_staged = {
                line.strip().lstrip("./") for line in staged_proc.stdout.splitlines() if line.strip()
            }
    except Exception:
        pass

    try:
        subprocess.run(
            [ruff_bin, "check", "--fix", *py_files],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        pass

    try:
        subprocess.run(
            [ruff_bin, "format", *py_files],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        pass

    modified_py: list[str] = []
    for rel in py_files:
        try:
            if (wt / rel).read_bytes() != before_bytes[rel]:
                modified_py.append(rel)
        except Exception:
            continue

    if not modified_py:
        return False

    if "--staged" in (effective_cmd or ""):
        files_to_stage = modified_py
    else:
        files_to_stage = [rel for rel in modified_py if rel in previously_staged]

    if files_to_stage:
        try:
            subprocess.run(
                ["git", "add", "--", *files_to_stage],
                cwd=str(wt),
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception:
            pass

    return True


def verify_chunk_worktree(
    worktree_dir: Path | str,
    verification_cmd: Optional[str] = None,
    prohibited_files: Optional[list[str]] = None,
    target_files: Optional[list[str]] = None,
    require_changes: bool = False,
) -> tuple[bool, str, str]:
    """Run deterministic Maker-Checker verification inside the chunk worktree.

    If `verification_cmd` is empty or omitted, automatically runs baseline py_compile +
    matching unit tests on `target_files` (or modified files in git status).
    Returns (passed, diff_stat_summary, error_output).
    """
    wt = Path(worktree_dir)
    if not wt.exists():
        return False, "", f"Worktree directory does not exist: {wt}"

    pf_ok, pf_err = preflight_check_verification_cmd(verification_cmd, wt, target_files=target_files)
    if not pf_ok:
        return False, "", pf_err

    st_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(wt),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if st_proc.returncode != 0:
        st_err = (st_proc.stderr or st_proc.stdout or "").strip()
        return False, "", f"Worktree git metadata error (exit {st_proc.returncode}): {st_err}"
    changed = [line[3:].strip().strip('"') for line in st_proc.stdout.splitlines() if len(line) > 3]

    if not changed and _recover_premature_worktree_commit(wt):
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if st_proc.returncode != 0:
            st_err = (st_proc.stderr or st_proc.stdout or "").strip()
            return False, "", f"Worktree git metadata error (exit {st_proc.returncode}): {st_err}"
        changed = [line[3:].strip().strip('"') for line in st_proc.stdout.splitlines() if len(line) > 3]

    if require_changes and not changed:
        return False, "", "Worker produced zero file changes in worktree (git status --porcelain is empty)."

    # 1. Check prohibited files were not modified
    if prohibited_files:
        violated = [f for f in changed if f in set(prohibited_files)]
        if violated:
            return False, "", f"Boundary violation: chunk modified prohibited file(s): {', '.join(violated)}"

    # 2. Blind diff grading (merge conflicts, debugger traps, comment-only diffs)
    if require_changes or changed:
        diff_ok, diff_err = grade_chunk_diff_blind(wt, target_files=target_files, require_changes=require_changes)
        if not diff_ok:
            return False, "", f"Blind diff grading failed: {diff_err}"

    # 3. Execute verification_cmd (or synthesized baseline gate if omitted)
    combined_changed_files: list[str] = []
    for f in (list(target_files or []) + list(changed)):
        if f and f not in combined_changed_files:
            combined_changed_files.append(f)

    effective_cmd = (verification_cmd or "").strip()
    if not effective_cmd:
        files_to_check = list(target_files) if target_files else changed
        effective_cmd = build_default_verification_cmd(files_to_check, worktree_dir=wt)

    repo_verify_cmd = detect_repo_verification_script(wt)
    if repo_verify_cmd and "scripts/verify.sh" not in effective_cmd:
        fast_staged_cmd = _build_fast_staged_verify_cmd(wt, changed_files=combined_changed_files)
        if effective_cmd and effective_cmd != "true":
            effective_cmd = f"{effective_cmd} && {fast_staged_cmd}"
        else:
            effective_cmd = fast_staged_cmd
    elif "scripts/verify.sh --staged" in effective_cmd:
        fast_staged_cmd = _build_fast_staged_verify_cmd(wt, changed_files=combined_changed_files)
        if effective_cmd.strip() == "sh scripts/verify.sh --staged":
            effective_cmd = fast_staged_cmd
        else:
            effective_cmd = effective_cmd.replace("sh scripts/verify.sh --staged", fast_staged_cmd)

    from tools.modal_verify import (
        filter_verify_cmd_for_changed_files,
        get_clamped_verify_env,
        has_heavy_go_static_analysis,
        run_or_offload_verify_cmd,
    )

    effective_cmd = filter_verify_cmd_for_changed_files(
        effective_cmd,
        combined_changed_files,
        cwd=wt,
    )

    env = get_clamped_verify_env(os.environ.copy(), verify_cmd=effective_cmd)
    env["PYTHONPATH"] = f"{wt}:{env.get('PYTHONPATH', '')}".strip(":")
    if not env.get("FORGE_CHUNK_WORKTREE"):
        env["FORGE_CHUNK_WORKTREE"] = os.path.normpath(os.path.abspath(str(wt)))

    modal_offload_enabled = os.environ.get("ZERO_MODAL_VERIFY_OFFLOAD", "").strip().lower() in ("1", "true", "yes")

    def _run_verify_once() -> tuple[int, str, str, bool]:
        if modal_offload_enabled or has_heavy_go_static_analysis(effective_cmd):
            ret, out, err = run_or_offload_verify_cmd(
                effective_cmd,
                cwd=wt,
                changed_files=combined_changed_files,
                timeout=int(VERIFY_CMD_TIMEOUT_SECONDS),
                prefer_modal=modal_offload_enabled or has_heavy_go_static_analysis(effective_cmd),
                base_env=env,
            )
            if ret == 124 and "timed out" in err.lower():
                return ret, out, err, True
            return ret, out, err, False

        bash_exec = "/bin/bash" if os.path.exists("/bin/bash") else None
        v_proc = subprocess.Popen(
            effective_cmd,
            shell=True,
            executable=bash_exec,
            cwd=str(wt),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=_apply_low_priority if hasattr(os, "nice") else None,
        )
        try:
            out, err = v_proc.communicate(timeout=VERIFY_CMD_TIMEOUT_SECONDS)
            return v_proc.returncode, out, err, False
        except subprocess.TimeoutExpired:
            _kill_process_group(v_proc)
            try:
                out, err = v_proc.communicate(timeout=5)
            except Exception:
                out, err = "", ""
            return 124, out, err, True
        finally:
            try:
                _reap_worktree_orphan_processes(wt)
            except Exception:
                pass

    v_ret, v_stdout, v_stderr, v_timed_out = _run_verify_once()
    if v_timed_out:
        combined = f"{v_stdout}\n{v_stderr}".strip()
        return (
            False,
            "",
            f"Verification command timed out after {int(VERIFY_CMD_TIMEOUT_SECONDS)}s:\n{combined[-1500:]}",
        )
    if v_ret != 0:
        combined = f"{v_stdout}\n{v_stderr}".strip()
        if _try_autofix_python_lint_format(
            wt,
            changed_files=changed,
            prohibited_files=prohibited_files,
            verify_output=combined,
            effective_cmd=effective_cmd,
        ):
            v_ret, v_stdout, v_stderr, v_timed_out = _run_verify_once()
            if v_timed_out:
                combined = f"{v_stdout}\n{v_stderr}".strip()
                return (
                    False,
                    "",
                    f"Verification command timed out after {int(VERIFY_CMD_TIMEOUT_SECONDS)}s:\n{combined[-1500:]}",
                )
        if v_ret != 0:
            combined = f"{v_stdout}\n{v_stderr}".strip()
            return False, "", f"Verification command failed (exit {v_ret}):\n{combined[-1500:]}"

    # 3. Run commit safety scanner if present
    safety_script = wt / "tools" / "validate_commit_safety.py"
    if not safety_script.exists():
        safety_script = WORKSPACE_DIR / "tools" / "validate_commit_safety.py"
    if safety_script.exists():
        s_proc = subprocess.run(
            [sys.executable, str(safety_script), str(wt)],
            cwd=str(wt),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if s_proc.returncode != 0:
            combined = f"{s_proc.stdout}\n{s_proc.stderr}".strip()
            return False, "", f"Commit safety scan failed:\n{combined[-1000:]}"

    # 4. Collect short diff stat
    diff_proc = subprocess.run(
        ["git", "diff", "--shortstat"],
        cwd=str(wt),
        capture_output=True,
        text=True,
        timeout=10,
    )
    diff_stat = diff_proc.stdout.strip() or "verified clean"
    return True, diff_stat, ""


_DRIFT_BUILTIN_NAMES = {
    "print", "len", "open", "range", "str", "int", "dict", "list", "set", "tuple",
    "bool", "float", "bytes", "type", "super", "id", "hash", "dir", "help", "input",
    "format", "repr", "iter", "next", "filter", "map", "zip", "enumerate", "any", "all",
    "min", "max", "sum", "abs", "round", "sorted", "reversed", "isinstance", "issubclass",
    "callable", "getattr", "setattr", "hasattr", "delattr", "self", "cls", "args", "kwargs",
    "true", "false", "none",
}

_DRIFT_PROSE_STOPWORDS = {
    "e.g", "ie", "see", "note", "warning", "tip", "caution", "important",
    "default", "optional", "required", "example", "including", "using",
    "with", "and", "or", "if", "when", "where", "why", "how", "what",
    "the", "a", "an", "in", "on", "at", "by", "for", "to", "from",
    "of", "as", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "can", "could", "should",
    "would", "may", "might", "must", "will", "shall", "not", "no",
    "but", "so", "such", "than", "too", "very", "just", "also",
    "step", "steps", "chunk", "chunks", "tier", "tiers", "mode", "version",
    "bash", "python", "python3", "sh", "git", "cd", "ls", "cat", "echo",
}


def _extract_prose_paren_spans(text: str) -> list[tuple[int, int, str]]:
    """Return top-level `(start, end, substring)` parenthetical spans outside inline backticks."""
    spans: list[tuple[int, int, str]] = []
    in_bt = False
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "`":
            in_bt = not in_bt
        elif not in_bt:
            if ch == "(":
                if depth == 0:
                    start = i
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    spans.append((start, i + 1, text[start : i + 1]))
                    start = -1
    return spans


def detect_skill_and_rule_drift(repo_dir: Path | str, target_files: list[str]) -> list[str]:
    """Scan .agents/skills/*/SKILL.md and .agents/rules/*.md for references to modified non-test files

    and verify whether any cited CLI flags (--flag) or Python function names (def_name() / symbol)
    no longer exist in the target files on disk. Returns concise drift warning strings.
    """
    repo_path = Path(repo_dir).resolve()
    if not repo_path.is_dir():
        return []

    def _is_test_path(f: str) -> bool:
        p = Path(f)
        name = p.name.lower()
        if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
            return True
        if any(part in ("tests", "test") for part in p.parts):
            return True
        return False

    non_test_targets: list[tuple[str, Path]] = []
    for tf in target_files:
        if not tf or _is_test_path(tf):
            continue
        p = Path(tf)
        full_path = (repo_path / p).resolve() if not p.is_absolute() else p.resolve()
        if full_path.exists() and full_path.is_file():
            try:
                rel = full_path.relative_to(repo_path).as_posix()
            except ValueError:
                rel = tf
            non_test_targets.append((rel, full_path))

    if not non_test_targets:
        return []

    doc_files: list[tuple[str, Path]] = []
    skills_dir = repo_path / ".agents" / "skills"
    if skills_dir.exists():
        for sk in sorted(skills_dir.glob("*/SKILL.md")):
            doc_files.append((f"SKILL.md ({sk.parent.name})", sk))

    rules_dir = repo_path / ".agents" / "rules"
    if rules_dir.exists():
        for r in sorted(rules_dir.glob("*.md")):
            doc_files.append((r.name, r))

    if not doc_files:
        return []

    def _extract_file_symbols(file_path: Path, content: str) -> set[str]:
        symbols: set[str] = set()
        if file_path.suffix == ".py":
            try:
                tree = ast.parse(content, filename=str(file_path))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        symbols.add(node.name)
                    elif isinstance(node, ast.Assign):
                        for t in node.targets:
                            if isinstance(t, ast.Name):
                                symbols.add(t.id)
                    elif isinstance(node, ast.AnnAssign):
                        if isinstance(node.target, ast.Name):
                            symbols.add(node.target.id)
            except Exception:
                for m in re.finditer(r'^(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', content, re.M):
                    symbols.add(m.group(1))
                for m in re.finditer(r'^class\s+([a-zA-Z_][a-zA-Z0-9_]*)\b', content, re.M):
                    symbols.add(m.group(1))
                for m in re.finditer(r'^([a-zA-Z_][a-zA-Z0-9_]*)\s*=', content, re.M):
                    symbols.add(m.group(1))
        return symbols

    def _flag_present(flag: str, content: str) -> bool:
        if flag in content:
            return True
        if flag.replace("-", "_") in content:
            return True
        return False

    anti_cite_re = re.compile(
        r"\b(?:never|avoid|do\s+not|don't)\s+(?:cite|citing|mention|mentioning|expose|exposing|leak|leaking)\b"
        r"|\b(?:file\s+(?:names?|paths?)|function(?:/method)?\s+names?|method\s+names?|code\s+identifiers?)\b",
        re.I,
    )
    py_file_re = re.compile(r"(?:\b|/)(?:[a-zA-Z0-9_./-]+/)?([a-zA-Z0-9_-]+\.py)\b")
    py_relpath_re = re.compile(r"(?:\b|/)((?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_-]+\.py)\b")
    lower_camel_re = re.compile(r"^[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*$")

    symbol_cache: dict[Path, set[str]] = {}

    def _get_cached_symbols(file_path: Path, content: Optional[str] = None) -> set[str]:
        resolved = file_path.resolve()
        if resolved in symbol_cache:
            return symbol_cache[resolved]
        if content is None:
            try:
                content = resolved.read_text(encoding="utf-8")
            except Exception:
                symbol_cache[resolved] = set()
                return set()
        syms = _extract_file_symbols(resolved, content)
        symbol_cache[resolved] = syms
        return syms

    def _resolve_doc_coref_symbols(doc_text: str, exclude_name: str) -> set[str]:
        coref_syms: set[str] = set()
        seen_paths: set[Path] = set()
        for m in py_relpath_re.finditer(doc_text):
            raw_ref = m.group(1).lstrip("/")
            base_name = Path(raw_ref).name
            if base_name == exclude_name:
                continue
            trimmed_ref = raw_ref[len("workspace/"):] if raw_ref.startswith("workspace/") else raw_ref
            for cand in (
                repo_path / trimmed_ref,
                repo_path / "tools" / base_name,
                repo_path / ".agents" / "hooks" / base_name,
            ):
                if cand.exists() and cand.is_file():
                    rc = cand.resolve()
                    if rc not in seen_paths:
                        seen_paths.add(rc)
                        coref_syms.update(_get_cached_symbols(rc))
                    break
        return coref_syms

    warnings: list[str] = []
    seen_warnings: set[str] = set()

    for rel_target, full_target in non_test_targets:
        target_name = full_target.name
        target_stem = full_target.stem
        allowed_dot_prefixes = {target_stem, f"{target_stem}_mod"}
        try:
            target_content = full_target.read_text(encoding="utf-8")
        except Exception:
            continue

        defined_symbols = _get_cached_symbols(full_target, target_content)
        has_lower_camel_defs = any(lower_camel_re.match(s) for s in defined_symbols)
        file_pattern = re.compile(r'(?:\b|/)' + re.escape(target_name) + r'\b')
        bare_bt_file_re = re.compile(r"^`?(?:[a-zA-Z0-9_./-]+/)?" + re.escape(target_name) + r"`?$")
        example_intro_re = re.compile(
            r"\b(?:e\.g\.?|i\.e\.?|such\s+as|like|including|examples?\s+include)\s+`?(?:[a-zA-Z0-9_./-]+/)?"
            + re.escape(target_name)
            + r"\b",
            re.I,
        )
        peer_bt_list_re = re.compile(
            r"`(?:[a-zA-Z0-9_./-]+/)?"
            + re.escape(target_name)
            + r"`\s*(?:,|\bor\b|\band\b|\bvs\.?\b|\bfrom\b)\s*`[a-zA-Z_][a-zA-Z0-9_]*\s*\([^`]*\)`",
            re.I,
        )
        bold_label_re = re.compile(r"\*\*[^*]*\([^)]*" + re.escape(target_name) + r"[^)]*\)[^*]*\*\*")
        cli_subcmd_after_target_re = re.compile(
            r"(?:\b|/)" + re.escape(target_name) + r"\s+\S+"
        )

        def _extract_direct_target_bt_flags(text_line: str) -> set[str]:
            out: set[str] = set()
            for bm in re.finditer(r"`([^`]+)`", text_line):
                inner = bm.group(1)
                if file_pattern.search(inner):
                    for flag in re.findall(r"(--[a-zA-Z0-9][a-zA-Z0-9_-]*)", inner):
                        out.add(flag)
            return out

        def _is_only_cli_subcommand_bt_mention(text_line: str) -> bool:
            matched_cli_bt = False

            def _strip_cli_bt(bm: re.Match) -> str:
                nonlocal matched_cli_bt
                inner = bm.group(1).strip()
                if file_pattern.search(inner) and cli_subcmd_after_target_re.search(inner):
                    matched_cli_bt = True
                    return " "
                return bm.group(0)

            rem = re.sub(r"`([^`]+)`", _strip_cli_bt, text_line)
            return matched_cli_bt and not file_pattern.search(rem)

        def _strip_foreign_cli_backticks(text_line: str) -> str:
            def _repl(bm: re.Match) -> str:
                inner = bm.group(1).strip()
                if file_pattern.search(inner):
                    return bm.group(0)
                if re.match(r"^(?:[a-zA-Z_][a-zA-Z0-9_]*\.)?[a-zA-Z_][a-zA-Z0-9_]*\s*\(.*\)$", inner):
                    return bm.group(0)
                if " " in inner:
                    return " "
                return bm.group(0)

            return re.sub(r"`([^`]+)`", _repl, text_line)

        def _accept_dotted_or_bare_sym(text_str: str, match_start: int) -> bool:
            if match_start > 0 and text_str[match_start - 1] == ".":
                prev_m = re.search(r"([a-zA-Z_][a-zA-Z0-9_]*)\.$", text_str[:match_start])
                return bool(prev_m and prev_m.group(1) in allowed_dot_prefixes)
            return True

        for doc_label, doc_path in doc_files:
            try:
                doc_text = doc_path.read_text(encoding="utf-8")
            except Exception:
                continue

            if not file_pattern.search(doc_text):
                continue

            doc_lines = doc_text.splitlines()
            n_lines = len(doc_lines)

            line_code_lang: list[Optional[str]] = [None] * n_lines
            active_fence_lang: Optional[str] = None
            for i_ln, raw_ln in enumerate(doc_lines):
                s_ln = raw_ln.strip()
                if s_ln.startswith("```"):
                    if active_fence_lang is None:
                        fence_info = s_ln[3:].strip()
                        active_fence_lang = fence_info.split()[0].lower() if fence_info else "text"
                    else:
                        active_fence_lang = None
                    line_code_lang[i_ln] = "__fence__"
                else:
                    line_code_lang[i_ln] = active_fence_lang

            flags_to_check: set[str] = set()
            symbols_to_check: set[str] = set()
            explicit_symbols: set[str] = set()

            for idx, line in enumerate(doc_lines):
                idx_lang = line_code_lang[idx]
                if idx_lang == "__fence__" or not file_pattern.search(line):
                    continue

                # 1. Explicit target symbol citation: `tool.py:symbol_name`
                for sym in re.findall(
                    r'(?:' + re.escape(rel_target) + r'|' + re.escape(target_name) + r'):([a-zA-Z_][a-zA-Z0-9_]*)',
                    line,
                ):
                    symbols_to_check.add(sym)
                    explicit_symbols.add(sym)

                context_entries: list[tuple[Optional[str], str]] = []

                if idx_lang is not None:
                    # Mention occurs inside a fenced code block
                    if idx_lang == "mermaid":
                        other_m_pys = {m.group(1) for m in py_file_re.finditer(line)} - {target_name}
                        if not other_m_pys:
                            for flag in re.findall(r'(--[a-zA-Z0-9][a-zA-Z0-9_-]*)', line):
                                flags_to_check.add(flag)
                        continue

                    if idx_lang in ("python", "py"):
                        unquoted = re.sub(r"""(['"])(?:\\.|(?!\1).)*\1""", " ", line)
                        if not file_pattern.search(unquoted) and target_stem not in unquoted:
                            continue
                        context_entries.append((idx_lang, line))
                        for j in range(idx + 1, min(idx + 15, n_lines)):
                            j_lang = line_code_lang[j]
                            if j_lang in (None, "__fence__"):
                                break
                            nxt = doc_lines[j]
                            if re.search(r'(?:\b|/)[a-zA-Z0-9_-]+\.py\b', nxt) and not file_pattern.search(nxt):
                                break
                            context_entries.append((j_lang, nxt))
                    else:
                        # Shell / CLI fenced block: walk back to start of backslash-continued command
                        cmd_start = idx
                        while (
                            cmd_start > 0
                            and line_code_lang[cmd_start - 1] not in (None, "__fence__")
                            and doc_lines[cmd_start - 1].rstrip().endswith("\\")
                        ):
                            cmd_start -= 1
                        head_line = doc_lines[cmd_start]
                        head_other_pys = {m.group(1) for m in py_file_re.finditer(head_line)} - {target_name}
                        first_target_pos = file_pattern.search(line)
                        first_other_on_line = any(
                            m.group(1) != target_name and first_target_pos and m.start() < first_target_pos.start()
                            for m in py_file_re.finditer(line)
                        )
                        if (head_other_pys and not file_pattern.search(head_line)) or first_other_on_line:
                            for qm in re.finditer(r"""(['"])((?:\\.|(?!\1).)*)\1""", line):
                                q_inner = qm.group(2).strip()
                                if file_pattern.search(q_inner) and " " in q_inner:
                                    for flag in re.findall(r'(--[a-zA-Z0-9][a-zA-Z0-9_-]*)', q_inner):
                                        flags_to_check.add(flag)
                            continue

                        context_entries.append((idx_lang, line))
                        for j in range(idx + 1, min(idx + 15, n_lines)):
                            j_lang = line_code_lang[j]
                            if j_lang in (None, "__fence__"):
                                break
                            if not doc_lines[j - 1].rstrip().endswith("\\"):
                                break
                            context_entries.append((j_lang, doc_lines[j]))
                else:
                    # Skip unrelated prose example / anti-citation lists on the same line
                    if anti_cite_re.search(line) or example_intro_re.search(line) or peer_bt_list_re.search(line):
                        flags_to_check.update(_extract_direct_target_bt_flags(line))
                        continue

                    if _is_only_cli_subcommand_bt_mention(line):
                        flags_to_check.update(_extract_direct_target_bt_flags(line))
                        continue

                    # 2. Scope context lines for this prose mention
                    paren_spans = _extract_prose_paren_spans(line)
                    target_paren_spans = [sp for sp in paren_spans if file_pattern.search(sp[2])]
                    line_without_parens = line
                    for s_idx, e_idx, _ in reversed(paren_spans):
                        line_without_parens = line_without_parens[:s_idx] + " " + line_without_parens[e_idx:]

                    is_heading = line.lstrip().startswith("#")
                    in_bold_label = bool(bold_label_re.search(line))
                    if (
                        target_paren_spans
                        and not file_pattern.search(line_without_parens)
                        and not is_heading
                        and not in_bold_label
                    ):
                        for _, _, sp_text in target_paren_spans:
                            inner_paren = sp_text[1:-1].strip()
                            other_pys = {m.group(1) for m in py_file_re.finditer(inner_paren)} - {target_name}
                            has_bare_file_bt = any(
                                bare_bt_file_re.match(bm.group(0)) for bm in re.finditer(r"`[^`]+`", inner_paren)
                            )
                            is_example_paren = (
                                bool(re.match(r"^(?:e\.g\.?|i\.e\.?|such\s+as|like|for\s+example)\b", inner_paren, re.I))
                                or bool(other_pys)
                                or (has_bare_file_bt and ("," in inner_paren or " or " in inner_paren or " and " in inner_paren))
                            )
                            if is_example_paren:
                                flags_to_check.update(_extract_direct_target_bt_flags(inner_paren))
                            else:
                                context_entries.append((None, inner_paren))
                        if not context_entries:
                            continue
                    else:
                        other_main_pys = {m.group(1) for m in py_file_re.finditer(line_without_parens)} - {target_name}
                        if other_main_pys:
                            flags_to_check.update(_extract_direct_target_bt_flags(line))
                            continue

                        context_entries = [(None, line)]
                        is_bullet = line.strip().startswith(("*", "-", "+")) or bool(re.match(r'^\s*\d+\.', line))
                        saw_fence_open = False

                        for j in range(idx + 1, min(idx + 15, n_lines)):
                            j_lang = line_code_lang[j]
                            if j_lang == "__fence__":
                                if saw_fence_open:
                                    break
                                saw_fence_open = True
                                continue
                            nxt = doc_lines[j]
                            s_nxt = nxt.strip()
                            if j_lang is None:
                                if s_nxt.startswith("#"):
                                    break
                                if is_bullet and (s_nxt.startswith(("*", "-", "+")) or bool(re.match(r'^\d+\.', s_nxt))):
                                    break
                                if re.search(r'(?:\b|/)[a-zA-Z0-9_-]+\.py\b', nxt) and not file_pattern.search(nxt):
                                    break
                                if anti_cite_re.search(nxt):
                                    continue
                                context_entries.append((None, nxt))
                            else:
                                if re.search(r'(?:\b|/)[a-zA-Z0-9_-]+\.py\b', nxt) and not file_pattern.search(nxt):
                                    break
                                context_entries.append((j_lang, nxt))

                # Extract flags and function citations from context_entries
                for c_lang, c_line in context_entries:
                    in_code = c_lang is not None
                    if in_code and c_lang not in ("python", "py"):
                        def _strip_foreign_quoted_cmd(qm: re.Match) -> str:
                            q_inner = qm.group(2)
                            q_other = {m.group(1) for m in py_file_re.finditer(q_inner)} - {target_name}
                            if q_other and not file_pattern.search(q_inner):
                                return " "
                            return qm.group(0)

                        scan_line = re.sub(r"""(['"])((?:\\.|(?!\1).)*)\1""", _strip_foreign_quoted_cmd, c_line)
                    elif in_code:
                        scan_line = c_line
                    else:
                        scan_line = _strip_foreign_cli_backticks(c_line)

                    # CLI flags: --foo-bar
                    for flag in re.findall(r'(--[a-zA-Z0-9][a-zA-Z0-9_-]*)', scan_line):
                        flags_to_check.add(flag)

                    # Form A: in backticks, e.g. `func()` or `mod.func(...)`
                    if not in_code:
                        for m in re.finditer(r'`(?:([a-zA-Z_][a-zA-Z0-9_]*)\.)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\([^`]*\)`', scan_line):
                            qual, sym = m.group(1), m.group(2)
                            if qual and qual not in allowed_dot_prefixes:
                                continue
                            low = sym.lower()
                            if low not in _DRIFT_BUILTIN_NAMES and low not in _DRIFT_PROSE_STOPWORDS:
                                symbols_to_check.add(sym)

                    # Form B: in Python code blocks or `def func_name(`
                    if c_lang in ("python", "py") or "def " in scan_line:
                        for m in re.finditer(r'\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(', scan_line):
                            if not _accept_dotted_or_bare_sym(scan_line, m.start()):
                                continue
                            sym = m.group(1)
                            low = sym.lower()
                            if low not in _DRIFT_BUILTIN_NAMES and low not in _DRIFT_PROSE_STOPWORDS:
                                if not (sym.isupper() and len(sym) > 1):
                                    symbols_to_check.add(sym)

                    # Form C: In prose, empty parentheses directly attached to identifier: `func_name()`
                    if not in_code:
                        for m in re.finditer(r'\b([a-zA-Z_][a-zA-Z0-9_]*)\(\)', scan_line):
                            if not _accept_dotted_or_bare_sym(scan_line, m.start()):
                                continue
                            sym = m.group(1)
                            low = sym.lower()
                            if low not in _DRIFT_BUILTIN_NAMES and low not in _DRIFT_PROSE_STOPWORDS:
                                if not (sym.isupper() and len(sym) > 1):
                                    symbols_to_check.add(sym)

            # Check CLI flags
            for flag in sorted(flags_to_check):
                if not _flag_present(flag, target_content):
                    warn = f"{doc_label} references removed flag/symbol {flag} in {rel_target}"
                    if warn not in seen_warnings:
                        seen_warnings.add(warn)
                        warnings.append(warn)

            # Check symbols
            doc_coref_symbols: Optional[set[str]] = None
            for sym in sorted(symbols_to_check):
                if sym in defined_symbols:
                    continue
                if (
                    full_target.suffix == ".py"
                    and sym not in explicit_symbols
                    and not has_lower_camel_defs
                    and lower_camel_re.match(sym)
                ):
                    continue
                if f"def {sym}(" in target_content or f"def {sym} (" in target_content:
                    continue
                if f"class {sym}" in target_content:
                    continue
                if re.search(r'\b' + re.escape(sym) + r'\s*=', target_content):
                    continue
                if sym not in explicit_symbols:
                    if doc_coref_symbols is None:
                        doc_coref_symbols = _resolve_doc_coref_symbols(doc_text, target_name)
                    if sym in doc_coref_symbols:
                        continue

                warn = f"{doc_label} references removed flag/symbol {sym} in {rel_target}"
                if warn not in seen_warnings:
                    seen_warnings.add(warn)
                    warnings.append(warn)

    return warnings


def _compact_papercut_text(value: Any, max_len: int = 350) -> str:
    """Collapse whitespace/newlines and cap length for completion envelope readability."""
    text = " ".join(str(value or "").split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


def _get_build_papercuts(conn: sqlite3.Connection, build_id: str) -> list[dict[str, Any]]:
    """Return papercut rows linked to build_id, or [] if the papercuts table does not exist."""
    try:
        cur = conn.execute(
            """
            SELECT id, title, symptom, evidence, severity, status
            FROM papercuts
            WHERE build_id = ?
            ORDER BY created_at ASC
            """,
            (build_id,),
        )
        cols = [d[0] for d in (cur.description or ())]
        results: list[dict[str, Any]] = []
        for row in cur.fetchall():
            if isinstance(row, sqlite3.Row) or hasattr(row, "keys"):
                results.append(dict(row))
            else:
                results.append(dict(zip(cols, row)))
        return results
    except sqlite3.OperationalError:
        return []


def _safe_channel_int(value: Any) -> int | None:
    """Normalize a Discord channel/thread ID to int, returning None when blank or invalid."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def format_origin_completion_envelope(
    build_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    autodeploy_result: dict | None = None,
) -> str:
    """Format the structured FORGE Completion Envelope sent to the originating channel Orchestrator."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return ""
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()
        linked_papercuts = _get_build_papercuts(conn, build_id)
        repo_key = _normalize_repo_basename(build["repo"])
        active_siblings = conn.execute(
            """
            SELECT id, repo FROM forge_builds
            WHERE id != ? AND status IN ('queued', 'running', 'awaiting_approval')
            """,
            (build_id,),
        ).fetchall()
        has_active_same_repo_sibling = any(
            _normalize_repo_basename(sib["repo"]) == repo_key for sib in active_siblings
        )

    fact_sheet = json.loads(build["fact_sheet_json"] or "[]")
    lines = [
        f"[FORGE BUILD COMPLETION ENVELOPE — `{build['id']}`]",
        f"**Build Title:** {build['title']}",
    ]
    if "objective" in build.keys() and build["objective"] and build["objective"].strip() != build["title"].strip():
        lines.append(f"**Objective:** {build['objective'].strip()}")
    lines.extend([
        f"**Repository:** `{build['repo']}`",
        f"**Status:** All {len(chunks)} chunk(s) passed deterministic Maker-Checker verification and merged.",
        "",
        "### Merged Chunks Ledger:",
    ])
    for c in chunks:
        pr_tag = f"PR #{c['pr_number']}" if c["pr_number"] else "Merged"
        diff_tag = f" ({c['diff_stat']})" if c["diff_stat"] else ""
        v_label = c["verification_cmd"] or "auto-baseline"
        lines.append(f"- **Chunk {c['chunk_index'] + 1}: {c['title']}** — {pr_tag}{diff_tag} [verified via `{v_label}`]")

    if fact_sheet:
        lines.append("\n### Original Context Fact Sheet:")
        for f in fact_sheet:
            lines.append(f"- {f}")

    if linked_papercuts:
        lines.append("\n### Resolved Papercut Bugs:")
        for pc in linked_papercuts:
            pc_title = _compact_papercut_text(
                pc.get("title") or pc.get("id") or "Untitled papercut",
                max_len=160,
            )
            pc_severity = str(pc.get("severity") or "medium").strip().lower()
            pc_status = str(pc.get("status") or "fixed").strip().lower()
            pc_symptom = _compact_papercut_text(pc.get("symptom"), max_len=350)
            pc_evidence = _compact_papercut_text(pc.get("evidence"), max_len=350)
            lines.append(f"- **{pc_title}** (severity: `{pc_severity}`, status: `{pc_status}`)")
            if pc_symptom:
                lines.append(f"  - Symptom: {pc_symptom}")
            if pc_evidence:
                lines.append(f"  - Evidence: {pc_evidence}")

    # Skill and rule drift audit across target files of merged chunks
    merged_chunks = [c for c in chunks if str(c["status"] or "").strip().lower() == "merged"]
    target_chunks = merged_chunks if merged_chunks else chunks
    all_target_files: list[str] = []
    for c in target_chunks:
        try:
            c_files = json.loads(c["target_files_json"] or "[]")
        except Exception:
            c_files = []
        if isinstance(c_files, list):
            for f in c_files:
                if isinstance(f, str) and f not in all_target_files:
                    all_target_files.append(f)

    repo_dir = build["repo"] or WORKSPACE_DIR
    try:
        drift_warnings = detect_skill_and_rule_drift(repo_dir, all_target_files)
    except Exception:
        drift_warnings = []
    if drift_warnings:
        lines.append("\n### Skill & Rule Drift Warnings:")
        for w in drift_warnings:
            lines.append(f"- {w}")

    reload_agents = _detect_build_reload_agents(build, chunks)
    if reload_agents:
        if _is_auto_reload_on_bridge_merge_enabled(build):
            agents_label = ", ".join(a.title() for a in reload_agents)
            defer_note = (
                " Another build for this repository is currently queued, running, or awaiting approval, "
                "so idle-gating will automatically defer the reload until active builds and turns finish."
                if has_active_same_repo_sibling
                else ""
            )
            reload_note = (
                f"\nThis build modified core bridge files (`touches_core_bridge=true`). "
                f"Idle-gated automatic in-place reload has been queued for {agents_label} "
                f"(no approval needed — each agent will reload automatically once idle).{defer_note}"
            )
        elif len(reload_agents) == 1:
            agent_label = reload_agents[0].title()
            reload_note = (
                f"\nThis build modified core bridge files (`touches_core_bridge=true`). "
                f"A FORGE Decision Card (`bridge_reload`) for {agent_label} has been posted to this channel "
                "so Ryan can approve an in-place reload with one click."
            )
        else:
            agents_label = ", ".join(a.title() for a in reload_agents)
            reload_note = (
                f"\nThis build modified core bridge files (`touches_core_bridge=true`). "
                f"Separate FORGE Decision Cards (`bridge_reload`) for {agents_label} ({len(reload_agents)} cards) "
                "have been posted to this channel so Ryan can approve each reload independently."
            )
    else:
        reload_note = ""
    brief_modes = _detect_brief_reload_modes(build, chunks)
    brief_reload_note = ""
    if brief_modes and _is_auto_reload_on_bridge_merge_enabled(build):
        brief_labels = " and ".join(f"BRIEF {m.title()}" for m in brief_modes)
        brief_reload_note = (
            f"\nIdle-gated automatic in-place reload has been queued for {brief_labels} "
            "(each daemon will reload cleanly between ticks)."
        )
    autodeploy_note = ""
    if isinstance(autodeploy_result, dict):
        ad_status = autodeploy_result.get("status")
        if ad_status == "triggered":
            task_id = autodeploy_result.get("task_id")
            task_tag = f" (task `{task_id}`)" if task_id else ""
            autodeploy_note = (
                f"\nAuto-deploy triggered for this repository{task_tag}; "
                "a completion wakeup will follow once Host 2 deploy and health checks finish."
            )
        elif ad_status == "deferred":
            autodeploy_note = (
                "\nAuto-deploy was deferred because another build for this repository is currently "
                "queued, running, or awaiting approval; it will deploy once the final queued build finishes."
            )
        elif ad_status == "error":
            err_msg = autodeploy_result.get("error") or "unknown error"
            autodeploy_note = f"\nAuto-deploy hook failed to launch ({err_msg})."

    is_papercut_build = bool(linked_papercuts) or str(build["title"] or "").strip().startswith("Papercut Drain")
    papercut_note = ""
    if is_papercut_build:
        papercut_note = (
            "\nThis build resolved queued papercut bug(s). Post a clear plain-English explanation in #zero-ops "
            "describing what was actually broken for Ryan and what the fix changed in everyday terms — "
            "with zero papercut IDs, build IDs, file paths, function names, or code jargon."
        )

    lines.append(
        "\nEvaluate the completed build ledger above against the original user request. "
        "Deliver a brief, single-message completion summary (1 short paragraph or 2–3 bullets, under 120 words) "
        "focusing strictly on WHAT changed for Ryan and WHY it works conceptually. "
        "Do NOT mention Python file names, function/method names, database table/column names, CSS/DOM selectors, "
        "internal variable names, FORGE build IDs, commit SHAs, or unit test pass counts unless Ryan explicitly asked where something lives in the code."
        + papercut_note
        + reload_note
        + brief_reload_note
        + autodeploy_note
    )
    return "\n".join(lines)


def format_origin_failure_envelope(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> str:
    """Format the structured FORGE Failure Envelope sent to the originating channel Orchestrator when a build 3-strikes."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return ""
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()
        repo_key = _normalize_repo_basename(build["repo"])
        active_siblings = conn.execute(
            """
            SELECT id, repo FROM forge_builds
            WHERE id != ? AND status IN ('queued', 'running', 'awaiting_approval')
            """,
            (build_id,),
        ).fetchall()
        has_active_same_repo_sibling = any(
            _normalize_repo_basename(sib["repo"]) == repo_key for sib in active_siblings
        )

    failed_chunk = next((c for c in chunks if c["status"] == "failed"), None)
    requeue_depth = int(_row_get(build, "requeue_depth", 0) or 0)
    max_depth = _get_max_silent_requeue_depth()
    lines = [
        f"[FORGE BUILD FAILURE ENVELOPE — `{build['id']}`]",
        f"**Build Title:** {build['title']}",
        f"**Repository:** `{build['repo']}`",
        f"**Retry Lineage:** Requeue {requeue_depth}/{max_depth}",
        "**Status:** ❌ Build halted after exhausting 3 Maker-Checker attempts (including Neon Medium / Neon High escalation).",
    ]
    if failed_chunk:
        lines.extend([
            f"**Failed Chunk:** Chunk {failed_chunk['chunk_index'] + 1} of {len(chunks)} — **{failed_chunk['title']}**",
            f"**Verification Gate:** `{failed_chunk['verification_cmd'] or 'auto-baseline'}`",
        ])
        attempt_ledger = _parse_json_value(_row_get(failed_chunk, "attempt_ledger_json"), [])
        if isinstance(attempt_ledger, list) and attempt_ledger:
            ledger_lines = format_attempt_ledger_lines(attempt_ledger)
            if ledger_lines:
                lines.append("\n### Per-Pass Attempt Ledger:")
                lines.extend(ledger_lines)
        if failed_chunk["last_error"]:
            lines.append(f"\n### Final Verification Error Traceback:\n```text\n{failed_chunk['last_error'][-1200:]}\n```")

    if requeue_depth < max_depth:
        lines.append(
            "\n### Orchestrator Self-Healing & Silent Retry Protocol:\n"
            "1. Inspect the failure traceback above and diagnose why the chunk failed Maker-Checker verification.\n"
            f"2. When re-queueing a corrected `ForgePlan`, set `\"is_retry\": true`, `\"retry_of_build_id\": \"{build['id']}\"`, "
            "and `\"retry_reason\": \"<what changed>\"` (at least 10 characters explaining what changed) in the plan dictionary "
            "so it auto-starts without requiring an interactive approval card.\n"
            "3. **SILENT RETRY INVARIANT:** You MUST emit strictly `[NO_REPLY]` when re-queueing a self-healing retry. "
            "Do NOT post intermediate failure chatter, worker timeout commentary, or retry announcements to this channel. "
            "Emit conversational messages ONLY if an unresolvable external blocker requires human input."
        )
    else:
        lines.append(
            "\n### 🛑 HUMAN ESCALATION REQUIRED (Silent Auto-Requeue Cap Reached):\n"
            f"1. This build lineage has reached the silent auto-requeue cap (`Requeue {requeue_depth}/{max_depth}`).\n"
            "2. **DO NOT silently auto-requeue** another build — further silent auto-requeues will be rejected by FORGE.\n"
            "3. Present the per-pass attempt ledger and failure traceback above to Ryan, explain what failed across retries, "
            "and wait for explicit human direction before enqueueing any override (`\"override_retry_cap\": true`)."
        )
    return "\n".join(lines)


def format_origin_handoff_envelope(
    build_id: str,
    db_path: Path | str = FORGE_DB_PATH,
) -> str:
    """Format the structured FORGE Handoff Envelope when a verified build is preserved on a remote branch."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return ""
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()
        repo_key = _normalize_repo_basename(build["repo"])
        active_siblings = conn.execute(
            """
            SELECT id, repo FROM forge_builds
            WHERE id != ? AND status IN ('queued', 'running', 'awaiting_approval')
            """,
            (build_id,),
        ).fetchall()
        has_active_same_repo_sibling = any(
            _normalize_repo_basename(sib["repo"]) == repo_key for sib in active_siblings
        )

    plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
    if not isinstance(plan_meta, dict):
        plan_meta = {}

    preserved_branch = str(plan_meta.get("ro_preserved_branch") or "").strip()
    if not preserved_branch:
        for c in reversed(chunks):
            cand_br = str(c["branch_name"] or "").strip()
            if cand_br.startswith("forge/ro-preserved-"):
                preserved_branch = cand_br
                break
    preserved_sha = str(plan_meta.get("ro_preserved_sha") or "").strip()
    repo_path = str(plan_meta.get("ro_preserved_repo") or build["repo"] or WORKSPACE_DIR).strip()
    default_branch = str(plan_meta.get("default_branch") or "").strip() or _get_repo_default_branch(repo_path)
    raw_ro_paths = plan_meta.get("ro_readonly_paths") or []
    ro_paths = [str(p).strip() for p in raw_ro_paths if str(p).strip()] if isinstance(raw_ro_paths, list) else []

    lines = [
        f"[FORGE BUILD HANDOFF — `{build['id']}`]",
        f"**Build Title:** {build['title']}",
    ]
    if "objective" in build.keys() and build["objective"] and build["objective"].strip() != build["title"].strip():
        lines.append(f"**Objective:** {build['objective'].strip()}")
    lines.extend([
        f"**Repository:** `{repo_path}`",
        f"**Default Branch:** `{default_branch}`",
        f"**Preserved Branch:** `{preserved_branch}`",
        f"**Verified Commit SHA:** `{preserved_sha or 'unknown'}`",
    ])
    if ro_paths:
        lines.append(
            f"**Read-Only Paths Blocking Vulcan Merge-Back:** {', '.join(f'`{p}`' for p in ro_paths[:10])}"
        )
    lines.extend([
        f"**Status:** All {len(chunks)} chunk(s) passed deterministic Maker-Checker verification and were pushed to `origin/{preserved_branch}` because Vulcan's target repo mount is read-only.",
        "",
        "### Verified Chunks Ledger:",
    ])
    for c in chunks:
        diff_tag = f" ({c['diff_stat']})" if c["diff_stat"] else ""
        v_label = c["verification_cmd"] or "auto-baseline"
        br_tag = f"`{c['branch_name']}`" if c["branch_name"] else "Verified"
        lines.append(f"- **Chunk {c['chunk_index'] + 1}: {c['title']}** — {br_tag}{diff_tag} [verified via `{v_label}`]")

    lines.extend([
        "",
        "### Required Landing Action (Zero Writable Workspace):",
        "Run the landing helper in your writable workspace to open/merge the PR and fast-forward pull:",
        "```bash",
        f"python3 /workspace/tools/forge.py land {build['id']}",
        "```",
    ])
    if build["touches_core_bridge"]:
        lines.append(
            f"\nNote: This build touches core bridge files (`touches_core_bridge=true`); stage/approve `bridge_reload` only AFTER landing onto `{default_branch}`."
        )
    lines.append(
        "\nOnce landed, deliver a brief, single-message completion summary to Ryan focusing on WHAT changed and WHY."
    )
    return "\n".join(lines)


def dispatch_build_handoff_to_origin(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> bool:
    """Wake the originating Orchestrator to land a verified read-only preserved FORGE branch."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return False

    envelope = format_origin_handoff_envelope(build_id, db_path=db_path)
    target_ch = build["origin_thread_id"] or build["origin_channel_id"]
    try:
        from tools.outbox import queue_outbox_message
        queue_outbox_message(
            channel=int(target_ch),
            content=envelope,
            source_turn=f"forge-handoff-{build_id}",
            msg_type="agent_turn",
            force=True,
        )
        return True
    except Exception as e:
        print(f"[FORGE] Failed dispatching build handoff to origin {target_ch}: {e}")
        return False


def _reconcile_papercuts_best_effort(db_path: Path | str = FORGE_DB_PATH) -> None:
    """Best-effort sync of papercut queue entries after a FORGE build finishes or fails."""
    try:
        try:
            from tools.papercuts import reconcile_papercut_builds
        except ImportError:
            from papercuts import reconcile_papercut_builds

        reconcile_papercut_builds(db_path=db_path)
    except Exception as exc:
        print(f"[FORGE] Best-effort papercut reconciliation skipped: {exc}")


def dispatch_build_failure_to_origin(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> bool:
    """Wake the Argon Orchestrator in the originating channel/thread when a FORGE build fails after 3 attempts."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return False

    _reconcile_papercuts_best_effort(db_path=db_path)
    envelope = format_origin_failure_envelope(build_id, db_path=db_path)
    target_ch = build["origin_thread_id"] or build["origin_channel_id"]
    try:
        from tools.outbox import queue_outbox_message
        queue_outbox_message(
            channel=int(target_ch),
            content=envelope,
            source_turn=f"forge-failed-{build_id}",
            msg_type="agent_turn",
            force=True,
        )
        return True
    except Exception as e:
        print(f"[FORGE] Failed dispatching build failure to origin {target_ch}: {e}")
        return False


DECISION_POST_CLAIM_TTL_SECONDS = 30.0


def post_pending_decision_cards(
    channel_id: Optional[int] = None,
    db_path: Path | str = FORGE_DB_PATH,
    token: Optional[str] = None,
    max_age_seconds: float = 86400.0,
) -> list[str]:
    """Post any pending Decision Cards whose Discord REST delivery hasn't completed yet (`message_id IS NULL`)."""
    now = time.time()
    cutoff = now - float(max_age_seconds)
    claim_cutoff = now - float(DECISION_POST_CLAIM_TTL_SECONDS)
    with get_db_connection(db_path) as conn:
        if channel_id is not None:
            rows = conn.execute(
                """
                SELECT id FROM forge_decisions
                WHERE status = 'pending' AND message_id IS NULL
                  AND (post_claimed_at IS NULL OR post_claimed_at <= ?)
                  AND channel_id = ? AND expires_at > ? AND created_at >= ?
                ORDER BY created_at ASC
                """,
                (claim_cutoff, int(channel_id), now, cutoff),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id FROM forge_decisions
                WHERE status = 'pending' AND message_id IS NULL
                  AND (post_claimed_at IS NULL OR post_claimed_at <= ?)
                  AND expires_at > ? AND created_at >= ?
                ORDER BY created_at ASC
                """,
                (claim_cutoff, now, cutoff),
            ).fetchall()

    posted: list[str] = []
    for r in rows:
        did = str(r["id"])
        msg_id = _post_decision_card_rest(did, db_path=db_path, token=token)
        if msg_id is not None:
            posted.append(did)
    return posted


def _normalize_repo_basename(repo: str | Path | None) -> str:
    """Return normalized lowercase basename for a repository path or URL."""
    raw = str(repo or "").strip().rstrip("/")
    if not raw:
        return ""
    name = Path(raw).name.lower()
    if name.endswith(".git"):
        name = name[:-4]
    return name


def _maybe_trigger_post_merge_autodeploy(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Trigger configured post-merge auto-deploy job unless opted out or a sibling build is active."""
    with get_db_connection(db_path) as conn:
        build = conn.execute(
            "SELECT id, repo, plan_json, origin_channel_id, origin_thread_id FROM forge_builds WHERE id = ?",
            (build_id,),
        ).fetchone()
        if not build:
            return {"status": "none"}

        repo_key = _normalize_repo_basename(build["repo"])
        hook = AUTO_DEPLOY_REPO_HOOKS.get(repo_key)
        if not hook:
            return {"status": "none"}

        try:
            plan_data = json.loads(build["plan_json"] or "{}")
        except Exception:
            plan_data = {}
        if isinstance(plan_data, dict):
            opt_val = plan_data.get("auto_deploy")
            if opt_val is False or (isinstance(opt_val, str) and opt_val.strip().lower() == "false"):
                return {"status": "none"}

        active_siblings = conn.execute(
            """
            SELECT id, repo FROM forge_builds
            WHERE id != ? AND status IN ('queued', 'running', 'awaiting_approval')
            """,
            (build_id,),
        ).fetchall()
        for sib in active_siblings:
            if _normalize_repo_basename(sib["repo"]) == repo_key:
                return {"status": "deferred", "reason": "sibling_build_active"}

        target_ch = build["origin_thread_id"] or build["origin_channel_id"] or get_default_origin_channel()

    try:
        meta = start_job(
            command=hook["command"],
            channel=str(target_ch),
            name=hook["name"],
            timeout=hook["timeout"],
            cwd=str(WORKSPACE_DIR),
            notify_on_success=True,
            synthesize=True,
            db_path=db_path,
        )
        return {"status": "triggered", "task_id": meta.get("task_id") if isinstance(meta, dict) else None}
    except Exception as e:
        print(f"[FORGE] Warning launching auto-deploy hook for {build_id}: {e}")
        return {"status": "error", "error": str(e)}


def dispatch_build_completion_to_origin(build_id: str, db_path: Path | str = FORGE_DB_PATH) -> bool:
    """Wake the Argon Orchestrator in the originating channel/thread when all chunks complete."""
    with get_db_connection(db_path) as conn:
        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
        if not build:
            return False
        chunks = conn.execute(
            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
            (build_id,),
        ).fetchall()

    _reconcile_papercuts_best_effort(db_path=db_path)
    plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
    if isinstance(plan_meta, dict) and str(plan_meta.get("ro_preserved_branch") or "").strip():
        return dispatch_build_handoff_to_origin(build_id, db_path=db_path)

    autodeploy_result = _maybe_trigger_post_merge_autodeploy(build_id, db_path=db_path)
    envelope = format_origin_completion_envelope(
        build_id,
        db_path=db_path,
        autodeploy_result=autodeploy_result,
    )
    with get_db_connection(db_path) as conn:
        linked_papercuts = _get_build_papercuts(conn, build_id)
    origin_thread_int = _safe_channel_int(_row_get(build, "origin_thread_id"))
    origin_channel_int = _safe_channel_int(_row_get(build, "origin_channel_id"))
    target_ch = _row_get(build, "origin_thread_id") or _row_get(build, "origin_channel_id")
    if (
        linked_papercuts
        and origin_thread_int != ZERO_OPS_CHANNEL_ID
        and origin_channel_int != ZERO_OPS_CHANNEL_ID
    ):
        target_ch = ZERO_OPS_CHANNEL_ID
    reload_agents = _detect_build_reload_agents(build, chunks)
    if reload_agents:
        if _is_auto_reload_on_bridge_merge_enabled(build):
            try:
                from tools.bridge_commands import queue_bridge_reload_request

                reload_data_dir = DATA_DIR if DATA_DIR != (WORKSPACE_DIR / "data") else None
                queue_bridge_reload_request(
                    reload_agents,
                    reason=f"FORGE build {build_id} ({build['title']})",
                    build_id=build_id,
                    initiator="forge",
                    data_dir=reload_data_dir,
                )
            except Exception as qr_err:
                print(f"[FORGE] Warning queueing auto-reload for {build_id}: {qr_err}")
        else:
            try:
                target_cid = int(target_ch)
                defer_baseball_post = (
                    target_cid == BASEBALL_CHANNEL_ID
                    and _get_discord_token(
                        for_forge_channel=False,
                        for_channel_id=BASEBALL_CHANNEL_ID,
                    )
                    is None
                )
                for target_agent in reload_agents:
                    agent_label = target_agent.title()
                    agent_summary = _BRIDGE_RELOAD_SUMMARIES.get(
                        target_agent,
                        f"**Approve Action:** Reloads the {agent_label} Discord bridge in-place to activate the update.",
                    )
                    stage_decision(
                        category="bridge_reload",
                        title=f"Reload {agent_label} Bridge: {build['title']}"[:100],
                        summary=agent_summary,
                        handler_type="bridge_reload",
                        payload={
                            "build_id": build_id,
                            "reason": f"FORGE build {build_id} ({build['title']})",
                            "target_agent": target_agent,
                        },
                        channel_id=target_cid,
                        ttl_seconds=86400.0,
                        db_path=db_path,
                        post_to_discord=not defer_baseball_post,
                    )
                if not defer_baseball_post:
                    post_pending_decision_cards(channel_id=target_cid, db_path=db_path)
            except Exception as de:
                print(f"[FORGE] Warning staging bridge_reload decision card for {build_id}: {de}")
    brief_modes = _detect_brief_reload_modes(build, chunks)
    if brief_modes and _is_auto_reload_on_bridge_merge_enabled(build):
        try:
            from tools.brief.daemon import queue_brief_reload_request

            queue_brief_reload_request(
                brief_modes,
                reason=f"FORGE build {build_id} ({build['title']})",
                build_id=build_id,
                initiator="forge",
                state_dir=DATA_DIR / "brief",
            )
        except Exception as br_err:
            print(f"[FORGE] Warning queueing BRIEF auto-reload for {build_id}: {br_err}")
    try:
        from tools.outbox import queue_outbox_message
        queue_outbox_message(
            channel=int(target_ch),
            content=envelope,
            source_turn=f"forge-complete-{build_id}",
            msg_type="agent_turn",
            force=True,
        )
        return True
    except Exception as e:
        print(f"[FORGE] Failed dispatching build completion to origin {target_ch}: {e}")
        return False


def _get_active_build_worker_ids(db_path: Path | str = FORGE_DB_PATH) -> set[str]:
    """Return all build_ids across local and peer data dirs whose per-build worker flock is currently held."""
    active_ids: set[str] = set()
    db_dirs = {Path(db_path).parent} | {p.parent for p in _get_peer_forge_db_paths(db_path)}
    for ddir in db_dirs:
        if not ddir.exists():
            continue
        try:
            for p in ddir.glob(".forge_build_worker_*.lock"):
                name = p.name
                for pref in (".forge_build_worker_ivy_", ".forge_build_worker_"):
                    if name.startswith(pref) and name.endswith(".lock"):
                        bid = name[len(pref):-len(".lock")]
                        if bid and _is_build_worker_lock_held(p):
                            active_ids.add(bid)
                        break
        except Exception:
            pass
    return active_ids


def reconcile_forge_on_boot(db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Clean up stale FORGE worktrees (/workspace/data/forge-worktrees/forge-wt-* and legacy /tmp/forge-wt-*) and reset interrupted running chunks on startup, preserving active worker worktrees."""
    if _is_prod_forge_env(db_path):
        try:
            consolidate_legacy_forge_db(primary_db_path=db_path)
        except Exception as e:
            print(f"[FORGE] consolidate_legacy_forge_db error: {e}", file=sys.stderr)

    locked_build_ids = _get_active_build_worker_ids(db_path) | _get_active_build_worker_ids(FORGE_DB_PATH)
    db_active_build_ids: set[str] = set()
    db_candidates: list[Path] = [Path(db_path)]
    if _is_prod_forge_env(db_path):
        for p_db in [FORGE_DB_PATH, *_get_peer_forge_db_paths(db_path)]:
            if p_db not in db_candidates and p_db.exists():
                db_candidates.append(p_db)
    for cand_db in db_candidates:
        if not cand_db.exists():
            continue
        try:
            with get_db_connection(cand_db) as conn:
                active_db_rows = conn.execute(
                    "SELECT id FROM forge_builds WHERE status IN ('running', 'queued')"
                ).fetchall()
                for r in active_db_rows:
                    if r["id"]:
                        db_active_build_ids.add(str(r["id"]))
        except Exception:
            pass

    active_build_ids = locked_build_ids | db_active_build_ids
    cleaned_wts = []
    cur_cwd = os.path.normpath(os.path.abspath(os.getcwd()))
    cur_cwd_real = os.path.realpath(cur_cwd)
    wt_roots: list[Path] = []
    seen_roots: set[str] = set()
    for cand_root in (get_forge_worktree_root(), Path("/tmp")):
        norm_root = os.path.normpath(os.path.abspath(str(cand_root)))
        if norm_root not in seen_roots:
            seen_roots.add(norm_root)
            wt_roots.append(Path(cand_root))

    wt_candidates: list[Path] = []
    seen_wt_paths: set[str] = set()
    for wt_root in wt_roots:
        if not wt_root.is_dir():
            continue
        for wt_p in wt_root.glob("forge-wt-*"):
            norm_wt = os.path.normpath(os.path.abspath(str(wt_p)))
            real_wt = os.path.realpath(norm_wt)
            dedup_key = real_wt if os.path.exists(real_wt) else norm_wt
            if dedup_key in seen_wt_paths:
                continue
            seen_wt_paths.add(dedup_key)
            wt_candidates.append(wt_p)

    for wt_p in wt_candidates:
        wt_path = str(wt_p)
        norm_wt = os.path.normpath(os.path.abspath(wt_path))
        real_wt = os.path.realpath(norm_wt)
        if (
            norm_wt == cur_cwd
            or cur_cwd.startswith(norm_wt.rstrip("/") + "/")
            or real_wt == cur_cwd_real
            or cur_cwd_real.startswith(real_wt.rstrip("/") + "/")
        ):
            continue
        wt_base = wt_p.name
        if any(wt_base.startswith(f"forge-wt-{bid}-") for bid in active_build_ids):
            continue
        try:
            _reap_worktree_orphan_processes(wt_p)
        except Exception:
            pass
        try:
            shutil.rmtree(wt_path, ignore_errors=True)
            cleaned_wts.append(wt_path)
        except Exception:
            pass

    cur_cwd_base = os.path.basename(cur_cwd.rstrip("/"))
    for repo_cand in (
        WORKSPACE_DIR,
        WORKSPACE_DIR / "repos" / "mirrormere",
        WORKSPACE_DIR / "market-sandbox",
        WORKSPACE_DIR / "kalshi-quant",
        WORKSPACE_DIR / "agora-roguelike",
        WORKSPACE_DIR / "sharkfin",
        Path("/baseball"),
        Path("/baseball/big-projections"),
    ):
        if (repo_cand / ".git").exists():
            git_lk = _acquire_repo_git_lock(repo_cand)
            try:
                wt_meta_root = repo_cand / ".git" / "worktrees"
                if wt_meta_root.is_dir():
                    for lock_file in wt_meta_root.glob("*/locked"):
                        wt_meta_name = lock_file.parent.name
                        if wt_meta_name == cur_cwd_base:
                            continue
                        try:
                            lock_reason = lock_file.read_text(encoding="utf-8", errors="ignore").strip()
                        except OSError:
                            lock_reason = ""
                        is_forge_wt = wt_meta_name.startswith("forge-wt-") or lock_reason.startswith("forge-active-")
                        if not is_forge_wt:
                            continue
                        is_active_wt = any(
                            wt_meta_name.startswith(f"forge-wt-{bid}-") or lock_reason == f"forge-active-{bid}"
                            for bid in active_build_ids
                        )
                        if not is_active_wt:
                            lock_file.unlink(missing_ok=True)
                subprocess.run(["git", "worktree", "prune"], cwd=str(repo_cand), capture_output=True, timeout=10)
            finally:
                _release_file_lock(git_lk)

    reset_chunks = 0
    pruned_jobs = 0
    with get_db_connection(db_path) as conn:
        running_builds = conn.execute(
            "SELECT id FROM forge_builds WHERE status IN ('running', 'queued')"
        ).fetchall()
        stale_build_ids = [r["id"] for r in running_builds if r["id"] not in locked_build_ids]
        if stale_build_ids:
            placeholders = ",".join("?" for _ in stale_build_ids)
            cur = conn.execute(
                f"UPDATE forge_chunks SET status = 'pending' WHERE status IN ('running', 'verifying') AND attempt_count < 3 AND build_id IN ({placeholders})",
                tuple(stale_build_ids),
            )
            reset_chunks = cur.rowcount
            conn.execute(
                f"UPDATE forge_builds SET status = 'queued', updated_at = ? WHERE status = 'running' AND id IN ({placeholders})",
                (time.time(), *stale_build_ids),
            )
        elif not locked_build_ids:
            cur = conn.execute(
                "UPDATE forge_chunks SET status = 'pending' WHERE status IN ('running', 'verifying') AND attempt_count < 3"
            )
            reset_chunks = cur.rowcount
            conn.execute(
                "UPDATE forge_builds SET status = 'queued', updated_at = ? WHERE status = 'running'",
                (time.time(),),
            )
        # Reconcile stale/dead forge_jobs and remove leaked /tmp test fixtures in production DB
        if _is_prod_forge_env(db_path):
            del_cur = conn.execute("DELETE FROM forge_jobs WHERE log_file LIKE '/tmp/%' OR id LIKE 'dt-test-%'")
            pruned_jobs += del_cur.rowcount
        active_jobs = conn.execute(
            "SELECT id, status, channel, worker_pid, child_pid, log_file, start_time, forge_message_id FROM forge_jobs WHERE status IN ('starting', 'running')"
        ).fetchall()
        reaped_jobs: list[tuple[str, object, float, Optional[float]]] = []
        now_ts = time.time()
        current_container = _get_current_container_role()
        for j in active_jobs:
            job_dir = _get_job_dir(j["id"])
            meta_file = job_dir / "meta.json"
            job_meta: dict[str, Any] = dict(j)
            if meta_file.exists():
                try:
                    loaded_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(loaded_meta, dict):
                        for k, v in loaded_meta.items():
                            if k not in job_meta or job_meta.get(k) in (None, ""):
                                job_meta[k] = v
                        for owner_k in ("created_by", "spec_author", "agent", "author"):
                            if loaded_meta.get(owner_k) not in (None, ""):
                                job_meta[owner_k] = loaded_meta[owner_k]
                except Exception:
                    pass
            job_owner = _resolve_job_author(job_meta)
            if job_owner != current_container:
                # PID namespaces are container-local; do not reap a peer container's jobs
                continue
            wpid = j["worker_pid"]
            cpid = j["child_pid"]
            alive = _is_pid_running(cpid) or _is_pid_running(wpid)
            if not alive:
                raw_log_file = str(job_meta.get("log_file") or "").strip()
                if raw_log_file:
                    try:
                        lp = Path(raw_log_file)
                        if lp.is_file() and (now_ts - lp.stat().st_mtime) < 120.0:
                            alive = True
                    except OSError:
                        pass
            if not alive and (now_ts - float(j["start_time"] or 0)) > 15.0:
                dur_s = max(0.0, now_ts - float(j["start_time"])) if j["start_time"] else None
                conn.execute(
                    "UPDATE forge_jobs SET status = 'unknown_exit', end_time = ?, duration_seconds = COALESCE(duration_seconds, ?) WHERE id = ?",
                    (now_ts, dur_s, j["id"]),
                )
                reaped_jobs.append((j["id"], j["forge_message_id"], now_ts, dur_s))
                pruned_jobs += 1

    for j_id, msg_id, end_ts, dur_s in reaped_jobs:
        job_dir = _get_job_dir(j_id)
        meta_file = job_dir / "meta.json"
        if meta_file.exists():
            try:
                m = json.loads(meta_file.read_text(encoding="utf-8"))
                m["status"] = "unknown_exit"
                m["end_time"] = end_ts
                if m.get("duration_seconds") is None and dur_s is not None:
                    m["duration_seconds"] = dur_s
                temp_file = job_dir / "meta.json.tmp"
                temp_file.write_text(json.dumps(m, indent=2), encoding="utf-8")
                temp_file.replace(meta_file)
            except Exception:
                pass
        has_msg_id = False
        try:
            has_msg_id = int(msg_id or 0) > 0
        except (TypeError, ValueError):
            has_msg_id = bool(msg_id)
        if has_msg_id:
            try:
                post_or_update_job_widget(j_id, db_path=db_path)
            except Exception:
                pass

    recovered_decisions = recover_stale_executing_decisions(db_path=db_path)
    cleared_reload_decisions: list[str] = []
    try:
        cleared_reload_decisions = clear_pending_reload_decisions_for_agent(
            reason="Agent boot/reload",
            db_path=db_path,
            update_discord=_is_prod_forge_env(db_path),
        )
    except Exception:
        cleared_reload_decisions = []
    return {
        "cleaned_worktrees": cleaned_wts,
        "reset_chunks": reset_chunks,
        "pruned_jobs": pruned_jobs,
        "recovered_decisions": recovered_decisions,
        "cleared_reload_decisions": cleared_reload_decisions,
    }


MAX_PARALLEL_BUILDS_PER_AGENT = 3
MAX_PARALLEL_CHUNKS_PER_BUILD = 1
ACTIVE_CHAT_MAX_PARALLEL_BUILDS = 2
ACTIVE_CHAT_MAX_PARALLEL_CHUNKS = 1
FORGE_LOAD_SHED_THRESHOLD = 12.0
FORGE_MIN_AVAILABLE_RAM_MB = 1800.0
CHUNK_WORKER_TIMEOUT_SECONDS = 1200.0
CHUNK_SILENT_STALL_TIMEOUT_SECONDS = 300.0
VERIFY_CMD_TIMEOUT_SECONDS = 300.0


def _get_available_ram_mb() -> float:
    """Return currently available system memory in MiB from /proc/meminfo, or 8192.0 as fallback."""
    meminfo_path = Path("/proc/meminfo")
    try:
        if meminfo_path.exists():
            avail_kb: Optional[int] = None
            free_kb = 0
            cached_kb = 0
            buffers_kb = 0
            for line in meminfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        avail_kb = int(parts[1])
                        break
                elif line.startswith("MemFree:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        free_kb = int(parts[1])
                elif line.startswith("Cached:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        cached_kb = int(parts[1])
                elif line.startswith("Buffers:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        buffers_kb = int(parts[1])
            if avail_kb is None:
                avail_kb = free_kb + cached_kb + buffers_kb
            return round(avail_kb / 1024.0, 2)
    except Exception:
        pass
    return 8192.0


def _has_active_interactive_turns(max_age_s: float = 600.0) -> bool:
    """Return True if any interactive conversational turn is currently active on Host 2 (after reaping stale entries)."""
    try:
        from tools.bridge_state import reap_stale_in_flight_entries
        reap_stale_in_flight_entries()
    except Exception:
        pass

    now = time.time()
    has_proc = Path("/proc/1").exists()
    candidates = [
        DATA_DIR / "in_flight_turn.json",
        Path("/opt/zero/workspace/data/in_flight_turn.json"),
    ]
    seen: set[Path] = set()
    for p in candidates:
        try:
            if not p.exists():
                continue
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            for k, v in data.items():
                if not str(k).isdigit() or not isinstance(v, dict):
                    continue
                ts = float(v.get("ts") or 0.0)
                if (now - ts) > max_age_s:
                    continue
                pid = v.get("pid")
                if has_proc and isinstance(pid, int) and pid > 1 and rp == (DATA_DIR / "in_flight_turn.json").resolve():
                    if not Path(f"/proc/{pid}").exists():
                        continue
                return True
        except Exception:
            pass
    return False


def _get_current_1m_load() -> float:
    """Return the current 1-minute system load average, or 0.0 on error."""
    try:
        return float(os.getloadavg()[0])
    except (AttributeError, OSError, IndexError, ValueError):
        return 0.0


def _get_protected_pids_and_pgids() -> tuple[set[int], set[int]]:
    """Return (protected_pids, protected_pgids) covering PID <= 1, self, ancestors, and their process groups."""
    ancestor_pids = _get_ancestor_pids()
    protected_pids = {0, 1, os.getpid()} | ancestor_pids
    protected_pgids: set[int] = {0, 1}
    try:
        protected_pgids.add(os.getpgrp())
    except OSError:
        pass
    if hasattr(os, "getpgid"):
        for apid in protected_pids:
            if apid <= 1:
                continue
            try:
                protected_pgids.add(os.getpgid(apid))
            except OSError:
                pass
    return protected_pids, protected_pgids


def _normalize_worktree_roots(wt_dir: Path | str) -> set[str]:
    """Return normalized absolute and realpath strings for `wt_dir`, never including `/`."""
    raw = str(wt_dir or "").strip()
    if not raw:
        return set()
    norm = os.path.normpath(os.path.abspath(raw))
    real = os.path.realpath(norm)
    roots: set[str] = set()
    for candidate in (norm, real):
        if candidate and candidate != "/":
            roots.add(candidate)
    return roots


def _path_is_within_roots(path_str: str, roots: set[str], *, exact_only: bool = False) -> bool:
    """Return True if `path_str` (stripping trailing ' (deleted)') matches or lies within `roots`."""
    cleaned = str(path_str or "").strip()
    if cleaned.endswith(" (deleted)"):
        cleaned = cleaned[: -len(" (deleted)")]
    if not cleaned:
        return False
    candidates = {os.path.normpath(os.path.abspath(cleaned))}
    try:
        candidates.add(os.path.realpath(cleaned))
    except OSError:
        pass
    for cand in candidates:
        if not cand or cand == "/":
            continue
        for root in roots:
            if cand == root:
                return True
            if not exact_only and cand.startswith(root.rstrip("/") + "/"):
                return True
    return False


def _find_worktree_orphan_pids(
    wt_dir: Path | str,
    *,
    chunk_id: Optional[str] = None,
    proc_root: Path | str = "/proc",
) -> list[int]:
    """Scan `proc_root` for non-zombie processes tied to `wt_dir` or `chunk_id` across setsid() boundaries.

    Matches a PID when either:
    - `<proc_root>/<pid>/environ` defines `FORGE_CHUNK_WORKTREE` matching `wt_dir` (normalized or realpath)
      or `FORGE_CHUNK_ID` matching `chunk_id` (when provided); or
    - `<proc_root>/<pid>/cwd` symlink target (stripping trailing ' (deleted)') equals or lies inside `wt_dir`.

    Never returns PID <= 1, `os.getpid()`, or any PID in `_get_ancestor_pids()`.
    Returns an empty list cleanly if `proc_root` does not exist (non-Linux fallback).
    """
    proc_path = Path(proc_root)
    if not proc_path.is_dir():
        return []
    roots = _normalize_worktree_roots(wt_dir)
    chunk_id_norm = str(chunk_id or "").strip()
    if not roots and not chunk_id_norm:
        return []

    excluded_pids = {0, 1, os.getpid()} | _get_ancestor_pids()
    try:
        entries = list(os.scandir(proc_path))
    except OSError:
        return []

    matched_pids: list[int] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 1 or pid in excluded_pids:
            continue
        pid_dir = proc_path / entry.name

        try:
            stat_txt = (pid_dir / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    continue
        except OSError:
            pass

        matched = False
        try:
            raw_env = (pid_dir / "environ").read_bytes()
            for item in raw_env.split(b"\x00"):
                if not item:
                    continue
                key, sep, val = item.decode("utf-8", errors="ignore").partition("=")
                if not sep:
                    continue
                if key == "FORGE_CHUNK_WORKTREE" and val and roots and _path_is_within_roots(val, roots, exact_only=True):
                    matched = True
                    break
                if chunk_id_norm and key == "FORGE_CHUNK_ID" and val == chunk_id_norm:
                    matched = True
                    break
        except OSError:
            pass

        if not matched and roots:
            try:
                cwd_target = os.readlink(str(pid_dir / "cwd"))
                if _path_is_within_roots(cwd_target, roots, exact_only=False):
                    matched = True
            except OSError:
                pass

        if matched:
            matched_pids.append(pid)

    return sorted(matched_pids)


def _reap_worktree_orphan_processes(
    wt_dir: Path | str,
    *,
    chunk_id: Optional[str] = None,
    grace_seconds: float = 2.0,
    proc_root: Path | str = "/proc",
) -> list[int]:
    """Terminate escaped/orphaned subprocesses tied to `wt_dir` or `chunk_id` with SIGTERM -> SIGKILL escalation."""
    matched_pids = _find_worktree_orphan_pids(wt_dir, chunk_id=chunk_id, proc_root=proc_root)
    if not matched_pids:
        return []

    protected_pids, protected_pgids = _get_protected_pids_and_pgids()
    target_pids = [pid for pid in matched_pids if pid > 1 and pid not in protected_pids]
    if not target_pids:
        return []

    proc_path = Path(proc_root)

    def _is_pid_alive_non_zombie(pid: int) -> bool:
        if pid <= 1:
            return False
        try:
            stat_txt = (proc_path / str(pid) / "stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
            return True
        except FileNotFoundError:
            return False
        except OSError:
            pass
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    target_pgids: set[int] = set()
    pid_to_pgid: dict[int, int] = {}
    if hasattr(os, "getpgid") and hasattr(os, "killpg"):
        for pid in target_pids:
            try:
                pgid = os.getpgid(pid)
                if pgid > 1 and pgid not in protected_pgids:
                    target_pgids.add(pgid)
                    pid_to_pgid[pid] = pgid
            except OSError:
                pass

    reaped_pids: set[int] = set()
    for pgid in sorted(target_pgids):
        try:
            os.killpg(pgid, signal.SIGTERM)
            for pid, p_pgid in pid_to_pgid.items():
                if p_pgid == pgid:
                    reaped_pids.add(pid)
        except OSError:
            pass
    for pid in target_pids:
        try:
            os.kill(pid, signal.SIGTERM)
            reaped_pids.add(pid)
        except OSError:
            pass

    deadline = time.monotonic() + max(0.0, float(grace_seconds))
    survivors = [pid for pid in target_pids if _is_pid_alive_non_zombie(pid)]
    while survivors and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
        survivors = [pid for pid in target_pids if _is_pid_alive_non_zombie(pid)]

    if survivors:
        survivor_pgids: set[int] = set()
        if hasattr(os, "getpgid") and hasattr(os, "killpg"):
            for pid in survivors:
                try:
                    pgid = os.getpgid(pid)
                    if pgid > 1 and pgid not in protected_pgids:
                        survivor_pgids.add(pgid)
                        pid_to_pgid[pid] = pgid
                except OSError:
                    pass
        for pid in survivors:
            orig_pgid = pid_to_pgid.get(pid)
            if orig_pgid and orig_pgid > 1 and orig_pgid not in protected_pgids:
                survivor_pgids.add(orig_pgid)

        for pgid in sorted(survivor_pgids):
            try:
                os.killpg(pgid, signal.SIGKILL)
                for pid in survivors:
                    if pid_to_pgid.get(pid) == pgid:
                        reaped_pids.add(pid)
            except OSError:
                pass
        for pid in survivors:
            try:
                os.kill(pid, signal.SIGKILL)
                reaped_pids.add(pid)
            except OSError:
                pass

        kill_deadline = time.monotonic() + 0.5
        while time.monotonic() < kill_deadline:
            if not any(_is_pid_alive_non_zombie(pid) for pid in survivors):
                break
            time.sleep(0.05)

    return sorted(reaped_pids)


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Force-terminate a subprocess and its entire process group so orphaned grandchildren cannot hold pipes open."""
    try:
        if hasattr(os, "killpg") and proc.pid and proc.pid > 1:
            protected_pids, protected_pgids = _get_protected_pids_and_pgids()
            pgid = os.getpgid(proc.pid)
            if proc.pid not in protected_pids and pgid > 1 and pgid not in protected_pgids:
                os.killpg(pgid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _resolve_latest_branch_ref(repo_dir: Path | str, default_branch: str) -> str:
    """Resolve the newest starting ref between local `<default_branch>` and `origin/<default_branch>` after fetch."""
    rp = Path(repo_dir)
    try:
        subprocess.run(["git", "fetch", "origin", default_branch], cwd=str(rp), capture_output=True, timeout=30)
    except Exception:
        pass
    try:
        chk_origin = subprocess.run(
            ["git", "rev-parse", "--verify", f"origin/{default_branch}"],
            cwd=str(rp),
            capture_output=True,
            timeout=10,
        )
        chk_local = subprocess.run(
            ["git", "rev-parse", "--verify", default_branch],
            cwd=str(rp),
            capture_output=True,
            timeout=10,
        )
        has_origin = chk_origin.returncode == 0
        has_local = chk_local.returncode == 0
        if has_origin and has_local:
            # If local default_branch contains origin/default_branch (i.e. local is equal or ahead), use local default_branch
            anc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", f"origin/{default_branch}", default_branch],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            )
            if anc.returncode == 0:
                return default_branch
            return f"origin/{default_branch}"
        if has_origin:
            return f"origin/{default_branch}"
        if has_local:
            return default_branch
    except subprocess.TimeoutExpired:
        if default_branch:
            return default_branch
    return "HEAD"


def _is_readonly_fs_git_error(err_text: str) -> bool:
    """Return True when git error output indicates a read-only filesystem (EROFS) failure."""
    if not err_text:
        return False
    lower = str(err_text).lower()
    if "read-only file system" in lower or "read-only filesystem" in lower:
        return True
    if re.search(r"\berofs\b", lower):
        return True
    if re.search(r"unable to (?:create|unlink|write|open)[^\n]*read-only", lower):
        return True
    return False


def _is_path_readonly(p: Path) -> bool:
    """Check whether an existing path is on a read-only mount or genuinely non-writable.

    Avoids falsely flagging Synology ``synoacl`` Btrfs paths that report legacy POSIX mode
    ``0o555``/``0o444`` even when ``ST_RDONLY`` is unset, ``os.access(..., os.W_OK)`` is
    True, and real writes/merges succeed.
    """
    import errno as _errno

    st_rdonly = getattr(os, "ST_RDONLY", 1)
    try:
        if hasattr(os, "statvfs"):
            vfs = os.statvfs(str(p))
            if getattr(vfs, "f_flag", 0) & st_rdonly:
                return True
    except OSError:
        pass
    try:
        if not os.access(str(p), os.W_OK):
            return True
    except OSError:
        pass
    if p.is_dir():
        try:
            st = os.stat(str(p))
            if (stat.S_IMODE(st.st_mode) & 0o222) == 0:
                probe_fd = None
                probe_path = ""
                try:
                    probe_fd, probe_path = tempfile.mkstemp(
                        prefix=".forge_ro_probe_",
                        dir=str(p),
                    )
                except OSError as exc:
                    if exc.errno in (_errno.EROFS, _errno.EACCES, _errno.EPERM):
                        return True
                finally:
                    if probe_fd is not None:
                        try:
                            os.close(probe_fd)
                        except OSError:
                            pass
                    if probe_path:
                        try:
                            os.unlink(probe_path)
                        except OSError:
                            pass
        except OSError:
            pass
    return False


def _detect_readonly_target_paths(repo_dir: Path | str, rel_paths: list[str]) -> list[str]:
    """Return relative target paths whose filesystem mount or permissions are read-only."""
    base = Path(repo_dir)
    readonly_paths: list[str] = []
    for raw_rel in rel_paths or []:
        rel = str(raw_rel or "").strip()
        if not rel or rel in readonly_paths:
            continue
        target = Path(rel) if Path(rel).is_absolute() else (base / rel)
        probes: list[Path] = []
        if target.exists():
            probes.append(target)
            if not target.is_dir() and target.parent.exists():
                probes.append(target.parent)
        else:
            cur = target.parent
            while not cur.exists() and cur != cur.parent:
                cur = cur.parent
            if cur.exists():
                probes.append(cur)

        if any(_is_path_readonly(probe) for probe in probes):
            readonly_paths.append(rel)
    return readonly_paths


def _get_dirty_tracked_paths(repo_dir: Path | str) -> list[str]:
    """Return tracked modified/staged file paths from `git status --porcelain` (excluding untracked `??` entries)."""
    rp = Path(repo_dir)
    try:
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if st_proc.returncode != 0:
            return []
    except Exception:
        return []

    paths: list[str] = []
    for raw_line in (st_proc.stdout or "").splitlines():
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        if xy in ("??", "!!"):
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            old_p, new_p = path_part.split(" -> ", 1)
            for cand in (old_p.strip().strip('"'), new_p.strip().strip('"')):
                if cand and cand not in paths:
                    paths.append(cand)
        else:
            cand = path_part.strip('"')
            if cand and cand not in paths:
                paths.append(cand)
    return paths


def _detect_blocking_readonly_merge_paths(
    repo_dir: Path | str,
    default_branch: str,
    wt_head_ref: str,
) -> list[str]:
    """Return read-only paths that actually block merging `wt_head_ref` into `default_branch`.

    Unrelated read-only bind-mount overlays (e.g. container-mounted `.agents/rules/` or
    `AGY.md` in Vulcan's workspace) do not prevent `git merge --ff-only` when the commit
    only modifies writable paths. Only paths touched by the commit itself (or all dirty
    tracked paths if `git diff` fails) are treated as merge-blocking.
    """
    rp = Path(repo_dir)
    commit_paths: Optional[list[str]] = None
    try:
        diff_proc = subprocess.run(
            ["git", "diff", "--name-only", f"{default_branch}...{wt_head_ref}"],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if diff_proc.returncode == 0:
            commit_paths = [
                ln.strip().strip('"')
                for ln in (diff_proc.stdout or "").splitlines()
                if ln.strip()
            ]
    except Exception:
        commit_paths = None

    if commit_paths is not None:
        return _detect_readonly_target_paths(rp, commit_paths)

    dirty_tracked = _get_dirty_tracked_paths(rp)
    return _detect_readonly_target_paths(rp, dirty_tracked) if dirty_tracked else []


def _preserve_readonly_merge_commit(
    repo_dir: Path | str,
    chunk_id: str,
    wt_head_ref: str,
    err_detail: str,
    readonly_paths: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Preserve a verified commit on `forge/ro-preserved-<chunk_id>` and push to origin when merge-back hits a read-only mount."""
    rp = Path(repo_dir)
    recovery_branch = f"forge/ro-preserved-{chunk_id}"
    commit_sha = str(wt_head_ref).strip()
    short_sha = commit_sha[:12]
    try:
        full_proc = subprocess.run(
            ["git", "rev-parse", str(wt_head_ref)],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if full_proc.returncode == 0 and full_proc.stdout.strip():
            commit_sha = full_proc.stdout.strip()
    except Exception:
        pass
    try:
        sha_proc = subprocess.run(
            ["git", "rev-parse", "--short", commit_sha],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if sha_proc.returncode == 0 and sha_proc.stdout.strip():
            short_sha = sha_proc.stdout.strip()
    except Exception:
        pass

    local_branch_created = False
    branch_note = f"preserved on local branch `{recovery_branch}`"
    try:
        br_proc = subprocess.run(
            ["git", "branch", "-f", recovery_branch, commit_sha],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if br_proc.returncode == 0:
            local_branch_created = True
        else:
            br_err = f"{br_proc.stdout or ''}\n{br_proc.stderr or ''}".strip()
            branch_note = f"failed to create recovery branch `{recovery_branch}` ({br_err[-200:]})"
    except Exception as be:
        branch_note = f"failed to create recovery branch `{recovery_branch}` ({be})"

    pushed = False
    push_note = ""
    try:
        has_origin = (
            subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            ).returncode
            == 0
        )
        if has_origin:
            push_target = recovery_branch if local_branch_created else f"{commit_sha}:refs/heads/{recovery_branch}"
            push_cmd, push_env = _build_git_push_args_and_env(rp, remote="origin", branch=push_target)
            push_proc = subprocess.run(
                push_cmd,
                cwd=str(rp),
                env=push_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if push_proc.returncode == 0:
                pushed = True
                push_note = f" and pushed to `origin/{recovery_branch}`"
            else:
                p_err = f"{push_proc.stdout or ''}\n{push_proc.stderr or ''}".strip()
                push_note = f" (best-effort push to origin failed: {p_err[-200:]})"
        else:
            push_note = " (no `origin` remote configured to push preserved branch)"
    except Exception as pe:
        push_note = f" (best-effort push to origin failed: {pe})"

    ro_list = [str(p) for p in (readonly_paths or []) if str(p).strip()]
    error_msg = ""
    if not pushed:
        paths_note = f" Read-only paths: {', '.join(ro_list[:10])}." if ro_list else ""
        excerpt = (err_detail or "").strip()[-1200:]
        error_msg = (
            f"[NON_RETRYABLE_READONLY_MOUNT] Cannot merge verified commit {short_sha} into {rp} due to a "
            f"read-only filesystem or mount; {branch_note}{push_note}.{paths_note}\n{excerpt}"
        ).strip()

    return {
        "pushed": pushed,
        "branch": recovery_branch,
        "commit_sha": commit_sha,
        "short_sha": short_sha,
        "local_branch_created": local_branch_created,
        "readonly_paths": ro_list,
        "error_msg": error_msg,
    }


def _extract_ebusy_unlink_paths(output: str) -> list[str]:
    """Extract unique relative paths from git EBUSY unlink error lines."""
    seen: set[str] = set()
    paths: list[str] = []
    for match in re.finditer(
        r"unable to unlink old ['\"]([^'\"]+)['\"]:\s*Device or resource busy",
        output or "",
        flags=re.IGNORECASE,
    ):
        rel = match.group(1)
        if rel and rel not in seen:
            seen.add(rel)
            paths.append(rel)
    return paths


def _resolve_repo_relative_path(repo_root: Path, rel_path: str) -> Optional[Path]:
    """Resolve rel_path strictly inside repo_root, rejecting traversal or symlink escapes."""
    raw = (rel_path or "").replace("\\", "/")
    if not raw:
        return None
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        return None
    root_resolved = repo_root.resolve()
    candidate = (root_resolved / rel).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        return None
    return candidate


def _recover_ebusy_ff_pull(
    repo_dir: Path,
    default_branch: str,
    pull_output: str,
) -> tuple[bool, list[str], str]:
    """Recover from EBUSY single-file bind-mount unlink failures during fast-forward pull."""
    ebusy_paths = _extract_ebusy_unlink_paths(pull_output)
    if not ebusy_paths:
        return False, [], ""

    repo_root = repo_dir.resolve()
    ebusy_targets: dict[str, Path] = {}
    for rel_p in ebusy_paths:
        target = _resolve_repo_relative_path(repo_root, rel_p)
        if target is None:
            return False, [], f"Refusing EBUSY recovery for unsafe path '{rel_p}' outside repository {repo_root}."
        ebusy_targets[rel_p] = target

    def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    fetch_proc = _run(["git", "fetch", "origin", default_branch], timeout=60)
    if fetch_proc.returncode != 0:
        f_err = f"{fetch_proc.stdout or ''}\n{fetch_proc.stderr or ''}".strip()
        return False, [], f"EBUSY recovery failed: git fetch origin {default_branch} failed: {f_err[-800:]}"

    target_ref = f"origin/{default_branch}"
    anc_proc = _run(["git", "merge-base", "--is-ancestor", "HEAD", target_ref], timeout=30)
    if anc_proc.returncode != 0:
        anc_err = f"{anc_proc.stdout or ''}\n{anc_proc.stderr or ''}".strip()
        return (
            False,
            [],
            f"Aborting EBUSY recovery: HEAD is not an ancestor of {target_ref}. {anc_err[-400:]}".strip(),
        )

    diff_proc = _run(["git", "diff", "--name-status", "--no-renames", f"HEAD..{target_ref}"], timeout=60)
    if diff_proc.returncode != 0:
        d_err = f"{diff_proc.stdout or ''}\n{diff_proc.stderr or ''}".strip()
        return False, [], f"EBUSY recovery failed: git diff --name-status failed: {d_err[-800:]}"

    update_rels: list[str] = []
    delete_rels: list[str] = []
    for line in (diff_proc.stdout or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            return False, [], f"EBUSY recovery failed: unexpected git diff --name-status line '{line}'."
        status = parts[0].strip()
        if status.startswith(("R", "C")) and len(parts) >= 3:
            if status.startswith("R"):
                delete_rels.append(parts[1])
            update_rels.append(parts[2])
        elif status == "D":
            delete_rels.append(parts[1])
        elif status in ("M", "A", "T"):
            update_rels.append(parts[1])
        else:
            return False, [], f"EBUSY recovery failed: unsupported diff status '{status}' for '{parts[1]}'."

    update_entries: list[tuple[str, Path]] = []
    for rel_p in update_rels:
        target = _resolve_repo_relative_path(repo_root, rel_p)
        if target is None:
            return False, [], f"Refusing EBUSY recovery for unsafe diff path '{rel_p}' outside repository {repo_root}."
        update_entries.append((rel_p, target))

    delete_entries: list[tuple[str, Path]] = []
    for rel_p in delete_rels:
        target = _resolve_repo_relative_path(repo_root, rel_p)
        if target is None:
            return False, [], f"Refusing EBUSY recovery for unsafe deleted path '{rel_p}' outside repository {repo_root}."
        delete_entries.append((rel_p, target))

    ebusy_set = set(ebusy_targets.keys())
    ebusy_deleted = [rel_p for rel_p, _ in delete_entries if rel_p in ebusy_set]
    if ebusy_deleted:
        return (
            False,
            [],
            f"Cannot delete EBUSY bind-mounted file(s) on {target_ref}: {', '.join(ebusy_deleted)}",
        )

    ebusy_updates = [(rel_p, tgt) for rel_p, tgt in update_entries if rel_p in ebusy_set]
    normal_updates = [rel_p for rel_p, _ in update_entries if rel_p not in ebusy_set]
    normal_deletes = [(rel_p, tgt) for rel_p, tgt in delete_entries if rel_p not in ebusy_set]

    for rel_p, target_path in ebusy_updates:
        show_proc = subprocess.run(
            ["git", "show", f"{target_ref}:{rel_p}"],
            cwd=str(repo_dir),
            capture_output=True,
            text=False,
            timeout=60,
        )
        if show_proc.returncode != 0:
            s_err = (show_proc.stderr or b"").decode("utf-8", errors="replace").strip()
            return False, [], f"EBUSY recovery failed: git show {target_ref}:{rel_p} failed: {s_err[-800:]}"
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with open(target_path, "wb") as fh:
                fh.write(show_proc.stdout)
        except OSError as exc:
            return False, [], f"EBUSY recovery failed writing '{rel_p}' in-place: {exc}"

    for idx in range(0, len(normal_updates), 100):
        batch = normal_updates[idx : idx + 100]
        co_proc = _run(["git", "checkout", target_ref, "--", *batch], timeout=60)
        if co_proc.returncode != 0:
            c_err = f"{co_proc.stdout or ''}\n{co_proc.stderr or ''}".strip()
            return False, [], f"EBUSY recovery failed: git checkout {target_ref} failed: {c_err[-800:]}"

    for rel_p, target_path in normal_deletes:
        try:
            if target_path.exists() or target_path.is_symlink():
                target_path.unlink()
        except OSError as exc:
            return False, [], f"EBUSY recovery failed unlinking deleted file '{rel_p}': {exc}"

    reset_proc = _run(["git", "reset", "--mixed", target_ref], timeout=60)
    if reset_proc.returncode != 0:
        r_err = f"{reset_proc.stdout or ''}\n{reset_proc.stderr or ''}".strip()
        return False, [], f"EBUSY recovery failed: git reset --mixed {target_ref} failed: {r_err[-800:]}"

    head_proc = _run(["git", "rev-parse", "HEAD"], timeout=15)
    ref_proc = _run(["git", "rev-parse", target_ref], timeout=15)
    head_sha = (head_proc.stdout or "").strip()
    ref_sha = (ref_proc.stdout or "").strip()
    if head_proc.returncode != 0 or ref_proc.returncode != 0 or not head_sha or head_sha != ref_sha:
        return (
            False,
            [],
            f"EBUSY post-recovery alignment check failed: HEAD ({head_sha}) != {target_ref} ({ref_sha}).",
        )

    touched_paths = [rel_p for rel_p, _ in update_entries] + [rel_p for rel_p, _ in delete_entries]
    for idx in range(0, len(touched_paths), 100):
        batch = touched_paths[idx : idx + 100]
        wt_diff = _run(["git", "diff", "--quiet", "HEAD", "--", *batch], timeout=30)
        idx_diff = _run(["git", "diff", "--cached", "--quiet", "--", *batch], timeout=30)
        st_proc = _run(["git", "status", "--porcelain", "--", *batch], timeout=30)
        if wt_diff.returncode != 0 or idx_diff.returncode != 0 or st_proc.returncode != 0 or (st_proc.stdout or "").strip():
            return (
                False,
                [],
                "EBUSY post-recovery verification failed: diff remains on updated paths after reset.",
            )

    return True, [rel_p for rel_p, _ in ebusy_updates], ""


def land_preserved_branch(
    branch_or_build_id: str,
    repo_dir: Optional[Path | str] = None,
    default_branch: Optional[str] = None,
    ff_only: bool = False,
    db_path: Path | str = FORGE_DB_PATH,
) -> dict[str, Any]:
    """Fetch a read-only preserved FORGE branch, land it via PR or ff-only merge, and fast-forward pull."""
    arg = str(branch_or_build_id or "").strip()
    if not arg:
        return {"ok": False, "error": "branch_or_build_id is required."}

    build_id: Optional[str] = None
    build_title = ""
    resolved_branch = arg
    resolved_repo = Path(repo_dir) if repo_dir else None
    resolved_default_branch = str(default_branch).strip() if default_branch else ""

    if arg.startswith("fg-"):
        with get_db_connection(db_path) as conn:
            build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (arg,)).fetchone()
            if not build:
                return {"ok": False, "build_id": arg, "error": f"FORGE build '{arg}' not found."}
            chunks = conn.execute(
                "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
                (arg,),
            ).fetchall()

        plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
        if not isinstance(plan_meta, dict):
            plan_meta = {}
        build_id = arg
        build_title = str(build["title"] or "").strip()
        resolved_branch = str(plan_meta.get("ro_preserved_branch") or "").strip()
        if not resolved_branch:
            for c in reversed(chunks):
                cand_br = str(c["branch_name"] or "").strip()
                if cand_br.startswith("forge/ro-preserved-"):
                    resolved_branch = cand_br
                    break
        if not resolved_branch:
            return {"ok": False, "build_id": arg, "error": f"Build '{arg}' has no preserved branch recorded."}

        if resolved_repo is None:
            raw_repo = str(plan_meta.get("ro_preserved_repo") or build["repo"] or WORKSPACE_DIR).strip()
            resolved_repo = Path(raw_repo)
        if not resolved_default_branch:
            resolved_default_branch = str(plan_meta.get("default_branch") or "").strip()
    elif resolved_repo is None:
        resolved_repo = Path(WORKSPACE_DIR)

    if resolved_branch.startswith("origin/"):
        resolved_branch = resolved_branch[len("origin/"):]

    if not resolved_default_branch:
        resolved_default_branch = _get_repo_default_branch(resolved_repo)

    def _run_cmd(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=str(resolved_repo),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _err_result(msg: str, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "build_id": build_id,
            "branch": resolved_branch,
            "repo": str(resolved_repo),
            "default_branch": resolved_default_branch,
            "error": msg,
        }
        out.update(extra)
        return out

    fetch_proc = _run_cmd(["git", "fetch", "origin", resolved_branch], timeout=60)
    if fetch_proc.returncode != 0:
        f_err = f"{fetch_proc.stdout or ''}\n{fetch_proc.stderr or ''}".strip()
        return _err_result(f"git fetch origin {resolved_branch} failed: {f_err[-800:]}")

    pr_number: Optional[int] = None
    pr_url: str = ""
    gh_bin = None if ff_only else shutil.which("gh")

    if gh_bin:
        method = "gh_pr"
        list_proc = _run_cmd(
            [gh_bin, "pr", "list", "--head", resolved_branch, "--state", "open", "--json", "number,url"],
            timeout=30,
        )
        if list_proc.returncode == 0 and (list_proc.stdout or "").strip():
            try:
                open_prs = json.loads(list_proc.stdout.strip())
                if isinstance(open_prs, list) and open_prs:
                    first_pr = open_prs[0]
                    if isinstance(first_pr, dict):
                        pr_number = int(first_pr["number"]) if first_pr.get("number") is not None else None
                        pr_url = str(first_pr.get("url") or "").strip()
            except Exception:
                pass

        if not pr_number and not pr_url:
            pr_title = build_title or f"chore(forge): land {resolved_branch}"
            pr_body = f"Land verified FORGE preserved branch `{resolved_branch}` onto `{resolved_default_branch}`."
            if build_id:
                pr_body = f"Build ID: `{build_id}`\n\n{pr_body}"
            create_proc = _run_cmd(
                [
                    gh_bin,
                    "pr",
                    "create",
                    "--base",
                    resolved_default_branch,
                    "--head",
                    resolved_branch,
                    "--title",
                    pr_title,
                    "--body",
                    pr_body,
                ],
                timeout=60,
            )
            if create_proc.returncode != 0:
                c_err = f"{create_proc.stdout or ''}\n{create_proc.stderr or ''}".strip()
                return _err_result(f"gh pr create failed: {c_err[-800:]}")
            out_lines = [ln.strip() for ln in (create_proc.stdout or "").splitlines() if ln.strip()]
            if out_lines:
                pr_url = out_lines[-1]
                m_num = re.search(r"/pull/(\d+)$", pr_url)
                if m_num:
                    pr_number = int(m_num.group(1))

        merge_target = str(pr_number) if pr_number else resolved_branch
        merge_proc = _run_cmd(
            [gh_bin, "pr", "merge", merge_target, "--merge", "--delete-branch"],
            timeout=60,
        )
        if merge_proc.returncode != 0:
            m_err = f"{merge_proc.stdout or ''}\n{merge_proc.stderr or ''}".strip()
            return _err_result(
                f"gh pr merge {merge_target} failed: {m_err[-800:]}",
                method=method,
                pr_number=pr_number,
                pr_url=pr_url,
            )
    else:
        method = "ff_only"
        ff_proc = _run_cmd(["git", "merge", "--ff-only", f"origin/{resolved_branch}"], timeout=30)
        if ff_proc.returncode != 0:
            ff_err = f"{ff_proc.stdout or ''}\n{ff_proc.stderr or ''}".strip()
            return _err_result(
                f"git merge --ff-only origin/{resolved_branch} failed: {ff_err[-800:]}",
                method=method,
            )

    ebusy_recovered_files: list[str] = []
    pull_proc = _run_cmd(["git", "pull", "--ff-only", "origin", resolved_default_branch], timeout=60)
    if pull_proc.returncode != 0:
        p_err = f"{pull_proc.stdout or ''}\n{pull_proc.stderr or ''}".strip()
        if _extract_ebusy_unlink_paths(p_err):
            rec_ok, ebusy_recovered_files, rec_err = _recover_ebusy_ff_pull(
                resolved_repo,
                resolved_default_branch,
                p_err,
            )
            if not rec_ok:
                return _err_result(
                    rec_err or f"git pull --ff-only origin {resolved_default_branch} failed: {p_err[-800:]}",
                    method=method,
                    pr_number=pr_number,
                    pr_url=pr_url,
                )
        else:
            return _err_result(
                f"git pull --ff-only origin {resolved_default_branch} failed: {p_err[-800:]}",
                method=method,
                pr_number=pr_number,
                pr_url=pr_url,
            )

    result: dict[str, Any] = {
        "ok": True,
        "build_id": build_id,
        "branch": resolved_branch,
        "repo": str(resolved_repo),
        "default_branch": resolved_default_branch,
        "method": method,
        "pr_number": pr_number,
        "pr_url": pr_url,
    }
    if ebusy_recovered_files:
        result["ebusy_recovered_files"] = ebusy_recovered_files
    return result


def _prepare_clean_repo_and_sync_base(
    repo_dir: Path | str,
    default_branch: str,
    before_merge: bool = False,
) -> str:
    """Ensure base repo has no wedged git operations, auto-stash dirty tracked files, and align local default_branch to latest_def_ref."""
    rp = Path(repo_dir).resolve()

    # 0. Ensure git safe.directory is configured for bind-mounted repositories (e.g. /workspace in Vulcan container)
    try:
        chk_safe = subprocess.run(["git", "config", "--global", "--get-all", "safe.directory"], capture_output=True, text=True, timeout=5)
        if "*" not in chk_safe.stdout.splitlines():
            subprocess.run(["git", "config", "--global", "--add", "safe.directory", "*"], capture_output=True, timeout=5)
    except Exception:
        pass

    # 1. Abort any wedged rebase, merge, or cherry-pick in repo_dir
    for abort_cmd in (
        ["git", "cherry-pick", "--abort"],
        ["git", "merge", "--abort"],
        ["git", "rebase", "--abort"],
    ):
        try:
            subprocess.run(abort_cmd, cwd=str(rp), capture_output=True, timeout=10)
        except Exception:
            pass

    # 2. Auto-stash dirty tracked files in repo_dir when repo_dir != WORKSPACE_DIR or before final merge
    is_workspace = (rp == Path(WORKSPACE_DIR).resolve())
    if not is_workspace or before_merge:
        try:
            st_diff = subprocess.run(["git", "diff", "--quiet"], cwd=str(rp), capture_output=True, timeout=15)
            st_cached = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(rp), capture_output=True, timeout=15)
            st_status = subprocess.run(["git", "status", "--porcelain"], cwd=str(rp), capture_output=True, text=True, timeout=15)
            if st_diff.returncode != 0 or st_cached.returncode != 0 or st_status.stdout.strip():
                stash_msg = f"forge-autostash-{int(time.time())}"
                stash_proc = subprocess.run(
                    ["git", "stash", "push", "-u", "-m", stash_msg],
                    cwd=str(rp),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if stash_proc.returncode != 0:
                    stash_err = f"{stash_proc.stdout or ''}\n{stash_proc.stderr or ''}".strip()
                    ro_hint = " (read-only filesystem detected)" if _is_readonly_fs_git_error(stash_err) else ""
                    print(
                        f"[FORGE] Warning: git stash push failed in {rp} (exit {stash_proc.returncode}){ro_hint}: "
                        f"{stash_err[-600:]}",
                        file=sys.stderr,
                    )
        except Exception as stash_exc:
            print(
                f"[FORGE] Warning: git stash push raised exception in {rp}: {stash_exc}",
                file=sys.stderr,
            )

    # 3. Resolve latest starting ref (fetch origin/<default_branch> and compare with local)
    latest_def_ref = _resolve_latest_branch_ref(rp, default_branch)

    # 4. Align local default_branch to latest_def_ref safely (never reset --hard on WORKSPACE_DIR
    #    when before_merge=False or on any repo with uncommitted edits in `git status --porcelain`).
    try:
        rev_local = subprocess.run(
            ["git", "rev-parse", default_branch],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        rev_latest = subprocess.run(
            ["git", "rev-parse", latest_def_ref],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()

        if rev_local and rev_latest and rev_local != rev_latest:
            local_is_behind = subprocess.run(
                ["git", "merge-base", "--is-ancestor", default_branch, latest_def_ref],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            ).returncode == 0
            st_check = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(rp),
                capture_output=True,
                text=True,
                timeout=15,
            )
            is_dirty = (st_check.returncode != 0) or bool(st_check.stdout.strip())
            cur_branch = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(rp),
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
            if cur_branch == default_branch:
                if not (is_workspace and not before_merge) and not is_dirty and local_is_behind:
                    subprocess.run(
                        ["git", "merge", "--ff-only", latest_def_ref],
                        cwd=str(rp),
                        capture_output=True,
                        timeout=15,
                    )
            else:
                if local_is_behind:
                    subprocess.run(
                        ["git", "fetch", ".", f"{latest_def_ref}:refs/heads/{default_branch}"],
                        cwd=str(rp),
                        capture_output=True,
                        timeout=15,
                    )
    except Exception:
        pass

    return latest_def_ref


def _unlock_and_remove_chunk_worktree(repo_dir: Path | str, wt_dir: Path | str) -> None:
    """Unlock and remove ONLY this specific chunk's worktree without running global `git worktree prune`."""
    rp = Path(repo_dir)
    wp = Path(wt_dir)
    try:
        _reap_worktree_orphan_processes(wp)
    except Exception:
        pass
    try:
        subprocess.run(["git", "worktree", "unlock", str(wp)], cwd=str(rp), capture_output=True, timeout=10)
    except Exception:
        pass
    wt_lock_marker = rp / ".git" / "worktrees" / wp.name / "locked"
    try:
        if wt_lock_marker.exists():
            wt_lock_marker.unlink(missing_ok=True)
    except Exception:
        pass
    try:
        subprocess.run(["git", "worktree", "remove", "--force", str(wp)], cwd=str(rp), capture_output=True, timeout=15)
    except Exception:
        pass
    if wp.exists():
        shutil.rmtree(wp, ignore_errors=True)
    wt_meta_dir = rp / ".git" / "worktrees" / wp.name
    if wt_meta_dir.is_dir():
        shutil.rmtree(wt_meta_dir, ignore_errors=True)


def _has_git_https_credential_helper(repo_dir: Path) -> bool:
    """Return True if git has a non-empty credential helper configured for HTTPS GitHub pushes."""
    for key in ("credential.https://github.com.helper", "credential.helper"):
        try:
            proc = subprocess.run(
                ["git", "config", "--get-all", key],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and any(ln.strip() for ln in proc.stdout.splitlines()):
                return True
        except Exception:
            pass
    return False


def _has_ssh_private_key(env: Optional[dict[str, str]] = None) -> bool:
    """Return True if an SSH key or explicit GIT_SSH_COMMAND is available for non-interactive SSH pushes."""
    eff_env = env if env is not None else os.environ
    if str(eff_env.get("GIT_SSH_COMMAND") or "").strip():
        return True
    ssh_dir = Path.home() / ".ssh"
    for key_name in ("id_ed25519", "id_rsa", "id_ecdsa"):
        if (ssh_dir / key_name).is_file():
            return True
    return False


def _get_remote_push_url(repo_dir: Path, remote: str = "origin") -> str:
    """Resolve the effective push URL for a git remote, preferring remote.<name>.pushurl."""
    for cmd in (["git", "remote", "get-url", "--push", remote], ["git", "remote", "get-url", remote]):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            continue
    return ""


def _build_git_push_args_and_env(
    repo_dir: Path | str,
    remote: str = "origin",
    branch: Optional[str] = None,
) -> tuple[list[str], dict[str, str]]:
    """Build non-interactive git push args and env with GIT_TERMINAL_PROMPT=0 and GitHub HTTPS auth fallback."""
    rp = Path(repo_dir).resolve()
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    remote_url = _get_remote_push_url(rp, remote)

    cmd: list[str] = ["git", "push", remote]
    gh_https = re.match(r"^https://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote_url, re.IGNORECASE)
    if gh_https and not _has_git_https_credential_helper(rp):
        owner, repo_name = gh_https.group(1), gh_https.group(2)
        gh_bin = shutil.which("gh")
        gh_authed = False
        if gh_bin:
            try:
                auth_proc = subprocess.run(
                    [gh_bin, "auth", "status"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                gh_authed = auth_proc.returncode == 0
            except Exception:
                gh_authed = False

        if gh_authed and gh_bin:
            cmd = ["git", "-c", f"credential.helper=!{gh_bin} auth git-credential", "push", remote]
        elif _has_ssh_private_key(env):
            ssh_url = f"git@github.com:{owner}/{repo_name}.git"
            cmd = ["git", "push", ssh_url]

    if branch:
        cmd.append(branch)
    return cmd, env


def _is_non_fast_forward_push_error(err_text: str) -> bool:
    """Return True when git push error output represents a retryable non-fast-forward rejection."""
    lower = str(err_text or "").lower()
    if not lower:
        return False
    non_retryable_markers = (
        "authentication failed",
        "permission denied",
        "could not read from remote",
        "403",
        "401",
        "pre-receive hook declined",
        "hook declined",
        "protected branch",
        "[remote rejected]",
    )
    if any(marker in lower for marker in non_retryable_markers):
        return False
    return (
        "non-fast-forward" in lower
        or "fetch first" in lower
        or "[rejected]" in lower
    )


def _push_with_rebase_retry(
    repo_dir: Path | str,
    branch: str,
    remote: str = "origin",
    log_fn: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """Push `branch` to `remote`, fetching and rebasing onto `<remote>/<branch>` once on non-fast-forward rejection.

    Returns None on success, or an error string preserving the `git push <remote> <branch> failed` prefix.
    """
    rp = Path(repo_dir).resolve()
    branch_name = str(branch or "").strip()
    if not branch_name:
        return f"git push {remote} {branch} failed: empty branch name"

    def _emit(msg: str) -> None:
        if log_fn is not None:
            try:
                log_fn(msg)
            except Exception:
                pass

    push_cmd, push_env = _build_git_push_args_and_env(rp, remote=remote, branch=branch_name)
    try:
        push_proc = subprocess.run(
            push_cmd,
            cwd=str(rp),
            env=push_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as pe:
        err_msg = f"git push {remote} {branch_name} failed/timed out: {pe}"
        _emit(err_msg)
        return err_msg

    if push_proc.returncode == 0:
        return None

    p_err = f"{push_proc.stdout}\n{push_proc.stderr}".strip()
    if not _is_non_fast_forward_push_error(p_err):
        err_msg = f"git push {remote} {branch_name} failed (exit {push_proc.returncode}):\n{p_err[-1400:]}"
        _emit(err_msg)
        return err_msg

    _emit(
        f"git push {remote} {branch_name} rejected (non-fast-forward); "
        f"fetching {remote}/{branch_name} and auto-rebasing before retry."
    )

    try:
        push_idx = push_cmd.index("push")
    except ValueError:
        push_idx = 1
    git_cfg_args = push_cmd[1:push_idx]
    target_remote = push_cmd[push_idx + 1] if len(push_cmd) > push_idx + 1 else remote

    fetch_cmd = [
        "git",
        *git_cfg_args,
        "fetch",
        target_remote,
        f"+refs/heads/{branch_name}:refs/remotes/{remote}/{branch_name}",
    ]
    try:
        fetch_proc = subprocess.run(
            fetch_cmd,
            cwd=str(rp),
            env=push_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as fe:
        err_msg = (
            f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
            f"git fetch {remote} {branch_name} failed/timed out: {fe}"
        )
        _emit(err_msg)
        return err_msg

    if fetch_proc.returncode != 0:
        f_err = f"{fetch_proc.stdout}\n{fetch_proc.stderr}".strip()
        err_msg = (
            f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
            f"git fetch {remote} {branch_name} failed (exit {fetch_proc.returncode}):\n{f_err[-1000:]}"
        )
        _emit(err_msg)
        return err_msg

    remote_tracking_ref = f"refs/remotes/{remote}/{branch_name}"
    cur_branch = ""
    is_clean = False
    try:
        cur_proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if cur_proc.returncode == 0:
            cur_branch = cur_proc.stdout.strip()
        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=15,
        )
        is_clean = (st_proc.returncode == 0) and not st_proc.stdout.strip()
    except Exception:
        cur_branch = ""
        is_clean = False

    retry_branch_arg = branch_name

    def _run_rebase_in_dir(work_dir: Path) -> Optional[str]:
        try:
            rb_proc = subprocess.run(
                ["git", "rebase", remote_tracking_ref],
                cwd=str(work_dir),
                env=push_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as rbe:
            try:
                subprocess.run(["git", "rebase", "--abort"], cwd=str(work_dir), capture_output=True, timeout=10)
            except Exception:
                pass
            return (
                f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
                f"auto-rebase onto {remote}/{branch_name} failed/timed out: {rbe}"
            )
        if rb_proc.returncode != 0:
            rb_err = f"{rb_proc.stdout}\n{rb_proc.stderr}".strip()
            try:
                subprocess.run(["git", "rebase", "--abort"], cwd=str(work_dir), capture_output=True, timeout=10)
            except Exception:
                pass
            return (
                f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
                f"auto-rebase onto {remote}/{branch_name} failed:\n{rb_err[-1200:]}"
            )
        return None

    if cur_branch == branch_name and is_clean:
        rb_fail = _run_rebase_in_dir(rp)
        if rb_fail:
            _emit(rb_fail)
            return rb_fail
    else:
        tmp_parent = Path(tempfile.mkdtemp(prefix="forge-push-rebase-"))
        tmp_wt = tmp_parent / "wt"
        try:
            wt_add = subprocess.run(
                ["git", "worktree", "add", "--detach", str(tmp_wt), f"refs/heads/{branch_name}"],
                cwd=str(rp),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if wt_add.returncode != 0:
                wt_err = f"{wt_add.stdout}\n{wt_add.stderr}".strip()
                err_msg = (
                    f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
                    f"failed creating temp rebase worktree for {branch_name}:\n{wt_err[-1000:]}"
                )
                _emit(err_msg)
                return err_msg

            rb_fail = _run_rebase_in_dir(tmp_wt)
            if rb_fail:
                _emit(rb_fail)
                return rb_fail

            sha_proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(tmp_wt),
                capture_output=True,
                text=True,
                timeout=10,
            )
            rebased_sha = sha_proc.stdout.strip() if sha_proc.returncode == 0 else ""
            if not rebased_sha:
                err_msg = (
                    f"git push {remote} {branch_name} failed (exit {push_proc.returncode}, non-fast-forward rejected); "
                    f"failed resolving rebased HEAD SHA for {branch_name}."
                )
                _emit(err_msg)
                return err_msg

            updated_local_branch = False
            if cur_branch != branch_name:
                br_upd = subprocess.run(
                    ["git", "branch", "-f", branch_name, rebased_sha],
                    cwd=str(rp),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                updated_local_branch = (br_upd.returncode == 0)
            if not updated_local_branch:
                retry_branch_arg = f"{rebased_sha}:refs/heads/{branch_name}"
        finally:
            _unlock_and_remove_chunk_worktree(rp, tmp_wt)
            shutil.rmtree(tmp_parent, ignore_errors=True)

    retry_cmd, retry_env = _build_git_push_args_and_env(rp, remote=remote, branch=retry_branch_arg)
    try:
        retry_proc = subprocess.run(
            retry_cmd,
            cwd=str(rp),
            env=retry_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception as rpe:
        err_msg = f"git push {remote} {branch_name} failed/timed out after auto-rebase: {rpe}"
        _emit(err_msg)
        return err_msg

    if retry_proc.returncode != 0:
        r_err = f"{retry_proc.stdout}\n{retry_proc.stderr}".strip()
        err_msg = (
            f"git push {remote} {branch_name} failed (exit {retry_proc.returncode}) after auto-rebase:\n"
            f"{r_err[-1400:]}"
        )
        _emit(err_msg)
        return err_msg

    _emit(f"git push {remote} {branch_name} succeeded after auto-rebase onto {remote}/{branch_name}.")
    return None


def _preflight_check_remote_push_auth(
    repo_dir: Path | str,
    remote: str = "origin",
) -> tuple[bool, str]:
    """Run a fast pre-flight remote reachability and push-auth check before spawning chunk 0."""
    rp = Path(repo_dir).resolve()
    remote_url = _get_remote_push_url(rp, remote)
    if not remote_url:
        return True, ""
    push_cmd, push_env = _build_git_push_args_and_env(rp, remote=remote)
    try:
        push_idx = push_cmd.index("push")
    except ValueError:
        push_idx = 1
    git_cfg_args = push_cmd[1:push_idx]
    target_remote = push_cmd[push_idx + 1] if len(push_cmd) > push_idx + 1 else remote

    gh_https = re.match(r"^https://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote_url, re.IGNORECASE)
    if gh_https and target_remote == remote and not git_cfg_args and not _has_git_https_credential_helper(rp):
        return (
            False,
            f"Remote push auth pre-flight failed for {rp}: HTTPS remote '{remote_url}' has no git credential helper, "
            "authenticated 'gh' CLI, or SSH key fallback available for non-interactive push.",
        )

    probe_cmd = ["git", *git_cfg_args, "ls-remote", "--heads", target_remote]
    try:
        probe_proc = subprocess.run(
            probe_cmd,
            cwd=str(rp),
            env=push_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if probe_proc.returncode != 0:
            p_err = f"{probe_proc.stdout}\n{probe_proc.stderr}".strip()
            return (
                False,
                f"Remote push auth pre-flight failed for {rp} ({target_remote}, exit {probe_proc.returncode}): "
                f"{p_err[-800:]}",
            )
    except Exception as exc:
        return False, f"Remote push auth pre-flight failed/timed out for {rp} ({target_remote}): {exc}"

    return True, ""


def _propagate_build_branches(
    repo_dir: Path | str,
    target_ref: str,
    build_row: Any,
) -> list[str]:
    """Deterministically propagate the completed build ref to the branches specified in propagate_branches."""
    if not build_row:
        return []
    branch_list: list[str] = []
    try:
        if isinstance(build_row, dict):
            raw_pb = build_row.get("propagate_branches_json") or build_row.get("propagate_branches")
        elif hasattr(build_row, "keys") and "propagate_branches_json" in build_row.keys():
            raw_pb = build_row["propagate_branches_json"]
        else:
            raw_pb = None

        if isinstance(raw_pb, list):
            branch_list = raw_pb
        elif isinstance(raw_pb, str):
            branch_list = json.loads(raw_pb or "[]")
    except Exception:
        branch_list = []

    if not isinstance(branch_list, list) or not branch_list:
        return []

    rp = Path(repo_dir).resolve()
    has_origin = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(rp),
        capture_output=True,
        timeout=10,
    ).returncode == 0
    propagated: list[str] = []
    for br in branch_list:
        br_name = str(br).strip()
        if not br_name:
            continue
        try:
            res = subprocess.run(
                ["git", "branch", "-f", br_name, target_ref],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            )
            if res.returncode == 0:
                propagated.append(br_name)
            if has_origin:
                try:
                    push_cmd, push_env = _build_git_push_args_and_env(rp, remote="origin", branch=br_name)
                    push_res = subprocess.run(
                        push_cmd,
                        cwd=str(rp),
                        env=push_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if push_res.returncode != 0:
                        p_err = f"{push_res.stdout}\n{push_res.stderr}".strip()
                        print(
                            f"[FORGE] Warning: git push origin {br_name} failed (exit {push_res.returncode}): {p_err}",
                            file=sys.stderr,
                        )
                except Exception as pe:
                    print(f"[FORGE] Warning: git push origin {br_name} failed/timed out: {pe}", file=sys.stderr)
        except Exception as e:
            print(f"[FORGE] Warning: propagate branch {br_name} to {target_ref} failed: {e}", file=sys.stderr)
    return propagated


def _rebase_ref_onto_target_in_temp_worktree(
    repo_dir: Path | str,
    candidate_ref: str,
    target_branch: str,
) -> tuple[bool, str, str]:
    """Rebase `candidate_ref` onto `target_branch` inside an isolated temporary worktree."""
    rp = Path(repo_dir).resolve()
    tmp_parent = Path(tempfile.mkdtemp(prefix="forge-merge-rebase-"))
    tmp_wt = tmp_parent / "wt"
    try:
        wt_add = subprocess.run(
            ["git", "worktree", "add", "--detach", str(tmp_wt), candidate_ref],
            cwd=str(rp),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if wt_add.returncode != 0:
            err = f"{wt_add.stdout}\n{wt_add.stderr}".strip()
            return False, candidate_ref, err
        rb_proc = subprocess.run(
            ["git", "rebase", target_branch],
            cwd=str(tmp_wt),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if rb_proc.returncode != 0:
            try:
                subprocess.run(["git", "rebase", "--abort"], cwd=str(tmp_wt), capture_output=True, timeout=10)
            except Exception:
                pass
            err = f"{rb_proc.stdout}\n{rb_proc.stderr}".strip()
            return False, candidate_ref, err
        sha_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(tmp_wt),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if sha_proc.returncode == 0 and sha_proc.stdout.strip():
            return True, sha_proc.stdout.strip(), ""
        return False, candidate_ref, "git rev-parse HEAD failed after rebase"
    except Exception as exc:
        try:
            subprocess.run(["git", "rebase", "--abort"], cwd=str(tmp_wt), capture_output=True, timeout=10)
        except Exception:
            pass
        return False, candidate_ref, str(exc)
    finally:
        _unlock_and_remove_chunk_worktree(rp, tmp_wt)
        shutil.rmtree(tmp_parent, ignore_errors=True)


def _merge_verified_ref_into_default_branch(
    repo_dir: Path | str,
    default_branch: str,
    candidate_ref: str,
    base_ref_label: str = "",
    max_attempts: int = 2,
    error_prefix: str = "",
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Merge or cherry-pick a verified commit ref into `default_branch` with bounded rebase retry on concurrent advance."""
    rp = Path(repo_dir).resolve()
    cur_candidate = str(candidate_ref).strip()
    label = base_ref_label or cur_candidate
    attempts = max(1, int(max_attempts))
    sync_err = ""
    ro_merge_err = ""
    final_ref = cur_candidate

    for attempt_idx in range(attempts):
        subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(rp), capture_output=True, timeout=10)
        _prepare_clean_repo_and_sync_base(rp, default_branch, before_merge=True)
        sync_err = ""
        ro_merge_err = ""

        try:
            already_in_main = subprocess.run(
                ["git", "merge-base", "--is-ancestor", cur_candidate, default_branch],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            )
            if already_in_main.returncode == 0:
                head_main = subprocess.run(
                    ["git", "rev-parse", default_branch],
                    cwd=str(rp),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                resolved_main = head_main.stdout.strip() if head_main.returncode == 0 and head_main.stdout.strip() else cur_candidate
                return {"ok": True, "final_ref": resolved_main, "sync_err": "", "ro_merge_err": ""}

            cur_b = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=str(rp),
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
            anc_main = subprocess.run(
                ["git", "merge-base", "--is-ancestor", default_branch, cur_candidate],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            )

            if anc_main.returncode == 0:
                if cur_b == default_branch:
                    ff_proc = subprocess.run(
                        ["git", "merge", "--ff-only", cur_candidate],
                        cwd=str(rp),
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    if ff_proc.returncode == 0:
                        return {"ok": True, "final_ref": cur_candidate, "sync_err": "", "ro_merge_err": ""}
                    ff_err = f"{ff_proc.stdout}\n{ff_proc.stderr}".strip()
                    if _is_readonly_fs_git_error(ff_err):
                        ro_merge_err = f"{error_prefix}git merge --ff-only {cur_candidate} failed:\n{ff_err[-1400:]}"
                        break
                    cp_proc = subprocess.run(
                        ["git", "cherry-pick", f"{default_branch}..{cur_candidate}"],
                        cwd=str(rp),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if cp_proc.returncode == 0:
                        new_head = subprocess.run(
                            ["git", "rev-parse", "HEAD"],
                            cwd=str(rp),
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if new_head.returncode == 0 and new_head.stdout.strip():
                            final_ref = new_head.stdout.strip()
                        return {"ok": True, "final_ref": final_ref, "sync_err": "", "ro_merge_err": ""}
                    subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(rp), capture_output=True, timeout=10)
                    cp_err = f"{cp_proc.stdout}\n{cp_proc.stderr}".strip()
                    if _is_readonly_fs_git_error(cp_err):
                        ro_merge_err = f"{error_prefix}git cherry-pick {default_branch}..{label} failed:\n{cp_err[-1400:]}"
                        break
                    sync_err = (
                        f"{error_prefix}Git cherry-pick {default_branch}..{label} conflicted; "
                        f"aborted cleanly without overwriting {default_branch}:\n{cp_err[-1400:]}"
                    )
                else:
                    ff_fetch = subprocess.run(
                        ["git", "fetch", ".", f"{cur_candidate}:refs/heads/{default_branch}"],
                        cwd=str(rp),
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    if ff_fetch.returncode == 0:
                        return {"ok": True, "final_ref": cur_candidate, "sync_err": "", "ro_merge_err": ""}
                    ff_err = f"{ff_fetch.stdout}\n{ff_fetch.stderr}".strip()
                    if _is_readonly_fs_git_error(ff_err):
                        ro_merge_err = f"{error_prefix}git fetch fast-forward update of {default_branch} failed:\n{ff_err[-1400:]}"
                        break
                    sync_err = (
                        f"{error_prefix}Git fast-forward update of {default_branch} failed; "
                        f"aborted cleanly without overwriting {default_branch}:\n{ff_err[-1400:]}"
                    )
            else:
                if cur_b == default_branch:
                    cp_proc = subprocess.run(
                        ["git", "cherry-pick", f"{default_branch}..{cur_candidate}"],
                        cwd=str(rp),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if cp_proc.returncode == 0:
                        new_head = subprocess.run(
                            ["git", "rev-parse", "HEAD"],
                            cwd=str(rp),
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if new_head.returncode == 0 and new_head.stdout.strip():
                            final_ref = new_head.stdout.strip()
                        return {"ok": True, "final_ref": final_ref, "sync_err": "", "ro_merge_err": ""}
                    subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(rp), capture_output=True, timeout=10)
                    cp_err = f"{cp_proc.stdout}\n{cp_proc.stderr}".strip()
                    if _is_readonly_fs_git_error(cp_err):
                        ro_merge_err = (
                            f"{error_prefix}git cherry-pick {default_branch}..{label} onto diverged "
                            f"{default_branch} failed:\n{cp_err[-1400:]}"
                        )
                        break
                    sync_err = (
                        f"{error_prefix}Git cherry-pick {default_branch}..{label} onto diverged {default_branch} conflicted; "
                        f"aborted cleanly without overwriting {default_branch}:\n{cp_err[-1400:]}"
                    )
                else:
                    sync_err = (
                        f"{error_prefix}Cannot non-destructively cherry-pick diverged {label} into {default_branch} "
                        f"while repo HEAD is on {cur_b}; aborted cleanly."
                    )
        except Exception as exc:
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(rp), capture_output=True, timeout=10)
            exc_err = f"{error_prefix}git merge/cherry-pick {label} failed/timed out: {exc}"
            if _is_readonly_fs_git_error(exc_err):
                ro_merge_err = exc_err
                break
            sync_err = exc_err

        if attempt_idx + 1 < attempts:
            if log_fn:
                log_fn(
                    f"Merge-back onto {default_branch} hit concurrent advance or divergence; "
                    f"re-syncing {default_branch} and rebasing {label} before retry ({attempt_idx + 2}/{attempts})."
                )
            _prepare_clean_repo_and_sync_base(rp, default_branch, before_merge=True)
            rb_ok, rebased_sha, rb_err = _rebase_ref_onto_target_in_temp_worktree(rp, cur_candidate, default_branch)
            if not rb_ok:
                if _is_readonly_fs_git_error(rb_err):
                    ro_merge_err = f"{error_prefix}git rebase onto {default_branch} failed:\n{rb_err[-1400:]}"
                elif rb_err:
                    sync_err = (
                        f"{error_prefix}Git cherry-pick/rebase {default_branch}..{label} conflicted; "
                        f"aborted cleanly without overwriting {default_branch}:\n{rb_err[-1400:]}"
                    )
                break
            cur_candidate = rebased_sha

    return {"ok": False, "final_ref": final_ref, "sync_err": sync_err, "ro_merge_err": ro_merge_err}


def _promote_and_push_other_build_repos(
    other_repo_dirs: list[Path],
    base_ref: str,
    build_row: Any,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Optional[str]:
    """Promote and push forge/release-<build_id> into default_branch for earlier repos in a multi-repo build.

    Returns None on success across all repos, or an error string if any repo fails promotion or push.
    """
    for other_repo in other_repo_dirs:
        rp = Path(other_repo).resolve()
        if not (rp / ".git").exists():
            continue
        other_lk = _acquire_repo_git_lock(rp)
        try:
            verify_ref = subprocess.run(
                ["git", "rev-parse", "--verify", f"refs/heads/{base_ref}"],
                cwd=str(rp),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if verify_ref.returncode != 0 or not verify_ref.stdout.strip():
                continue
            ref_sha = verify_ref.stdout.strip()
            other_default = _get_repo_default_branch(rp)
            merge_res = _merge_verified_ref_into_default_branch(
                rp,
                other_default,
                ref_sha,
                base_ref_label=base_ref,
                max_attempts=2,
                error_prefix=f"Multi-repo promote ({rp}): ",
                log_fn=log_fn,
            )
            final_ref = merge_res["final_ref"]
            sync_err = merge_res["ro_merge_err"] or merge_res["sync_err"]

            if sync_err:
                if log_fn:
                    log_fn(sync_err)
                return sync_err

            subprocess.run(
                ["git", "branch", "-f", base_ref, final_ref],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            )

            has_origin = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=str(rp),
                capture_output=True,
                timeout=10,
            ).returncode == 0
            if has_origin:
                try:
                    push_cmd, push_env = _build_git_push_args_and_env(rp, remote="origin", branch=other_default)
                    push_proc = subprocess.run(
                        push_cmd,
                        cwd=str(rp),
                        env=push_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if push_proc.returncode != 0:
                        p_err = f"{push_proc.stdout}\n{push_proc.stderr}".strip()
                        err_msg = (
                            f"Multi-repo promote ({rp}): git push origin {other_default} failed (exit {push_proc.returncode}):\n"
                            f"{p_err[-1400:]}"
                        )
                        if log_fn:
                            log_fn(err_msg)
                        return err_msg
                except Exception as pe:
                    err_msg = f"Multi-repo promote ({rp}): git push origin {other_default} failed/timed out: {pe}"
                    if log_fn:
                        log_fn(err_msg)
                    return err_msg

            _propagate_build_branches(rp, base_ref, build_row)
            if log_fn:
                log_fn(f"Multi-repo promote ({rp}): promoted {base_ref} -> {other_default} ({final_ref[:8]})")
        finally:
            _release_file_lock(other_lk)
    return None


def _get_build_target_pairs(
    conn: sqlite3.Connection,
    build_id: str,
) -> set[tuple[str, str]]:
    """Return the set of `(resolved_repo_path, normalized_target_file)` across all chunks of `build_id`."""
    b_row = conn.execute("SELECT repo FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
    default_repo = str(Path(str((b_row["repo"] if b_row else None) or "/workspace").strip()).resolve())
    c_rows = conn.execute(
        "SELECT repo, target_files_json FROM forge_chunks WHERE build_id = ?",
        (build_id,),
    ).fetchall()
    pairs: set[tuple[str, str]] = set()
    for r in c_rows:
        ch_repo = str(Path(str(r["repo"] or default_repo).strip()).resolve())
        for tf in _normalize_file_list(json.loads(r["target_files_json"] or "[]")):
            norm_tf = _normalize_repo_target_file(ch_repo, tf)
            if norm_tf:
                pairs.add((ch_repo, norm_tf))
    return pairs


def _build_has_serialize_repo(conn: sqlite3.Connection, build_id: str) -> bool:
    """Return True if the build's persisted plan_json sets serialize_repo=True."""
    row = conn.execute("SELECT plan_json FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
    if not row:
        return False
    try:
        pdata = json.loads(row["plan_json"] or "{}")
        return bool(isinstance(pdata, dict) and pdata.get("serialize_repo"))
    except Exception:
        return False


def _build_overlaps_earlier_builds(
    cand_build_id: str,
    earlier_build_ids: set[str] | list[str],
    db_path: Path | str = FORGE_DB_PATH,
) -> bool:
    """Return True if `cand_build_id` shares any `(repo, target_file)` (or repo when `serialize_repo` is set) with any build in `earlier_build_ids`."""
    other_ids = [str(bid) for bid in earlier_build_ids if str(bid) and str(bid) != str(cand_build_id)]
    if not other_ids:
        return False
    with get_db_connection(db_path) as conn:
        cand_pairs = _get_build_target_pairs(conn, cand_build_id)
        cand_repos = {repo for repo, _ in cand_pairs}
        cand_serialize = _build_has_serialize_repo(conn, cand_build_id)
        for obid in other_ids:
            other_pairs = _get_build_target_pairs(conn, obid)
            if cand_pairs and (cand_pairs & other_pairs):
                return True
            if cand_serialize or _build_has_serialize_repo(conn, obid):
                other_repos = {repo for repo, _ in other_pairs}
                if cand_repos & other_repos:
                    return True
    return False


def _acquire_repo_git_lock(repo_dir: Path | str):
    """Acquire an exclusive file lock for git ref/branch/worktree mutations on `repo_dir`."""
    rp = Path(repo_dir).resolve()
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", str(rp)).strip("_")
    lock_path = DATA_DIR / f".forge_git_repo_{slug}.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _release_file_lock(fh) -> None:
    if not fh:
        return
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def _is_build_worker_lock_held(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a+", encoding="utf-8") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return True
            else:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                return False
    except Exception:
        return False


def _chunks_are_eligible_in_parallel(
    cand_chunk: sqlite3.Row,
    all_chunks: list[sqlite3.Row],
    running_chunks: list[sqlite3.Row],
) -> bool:
    """Return True if `cand_chunk` has all explicit dependencies merged and shares zero target files with unmerged earlier or currently running chunks."""
    cand_idx = int(cand_chunk["chunk_index"])
    deps_raw = cand_chunk["depends_on_json"] if "depends_on_json" in cand_chunk.keys() else "[]"
    try:
        explicit_deps = {int(x) for x in json.loads(deps_raw or "[]")}
    except Exception:
        explicit_deps = set()

    merged_indices = {int(c["chunk_index"]) for c in all_chunks if c["status"] == "merged"}
    if not explicit_deps.issubset(merged_indices):
        return False

    cand_repo = str(Path(str(cand_chunk["repo"] or "/workspace").strip()).resolve())
    cand_files = {
        nf
        for nf in (_normalize_repo_target_file(cand_repo, f) for f in json.loads(cand_chunk["target_files_json"] or "[]"))
        if nf
    }

    # Implicit dependency: if an earlier unmerged chunk touches any of the same files in the same repo, wait for it
    for c in all_chunks:
        c_idx = int(c["chunk_index"])
        if c_idx >= cand_idx or c["status"] == "merged":
            continue
        c_repo = str(Path(str(c["repo"] or "/workspace").strip()).resolve())
        if c_repo != cand_repo:
            continue
        c_files = {
            nf
            for nf in (_normalize_repo_target_file(c_repo, f) for f in json.loads(c["target_files_json"] or "[]"))
            if nf
        }
        if cand_files & c_files:
            return False

    # Also ensure zero overlap with any currently running chunk in this build
    for rc in running_chunks:
        rc_repo = str(Path(str(rc["repo"] or "/workspace").strip()).resolve())
        if rc_repo != cand_repo:
            continue
        rc_files = {
            nf
            for nf in (_normalize_repo_target_file(rc_repo, f) for f in json.loads(rc["target_files_json"] or "[]"))
            if nf
        }
        if cand_files & rc_files:
            return False

    return True


class ForgeSupervisor:
    """Asynchronous background supervisor for FORGE build chunks (up to 3 parallel builds x 3 parallel chunks) and Decision Card expiry."""

    def __init__(
        self,
        db_path: Path | str = FORGE_DB_PATH,
        max_parallel_builds: int = MAX_PARALLEL_BUILDS_PER_AGENT,
        max_parallel_chunks: int = MAX_PARALLEL_CHUNKS_PER_BUILD,
    ):
        self.db_path = Path(db_path)
        self.max_parallel_builds = max_parallel_builds
        self.max_parallel_chunks = max_parallel_chunks
        self._active_build_procs: dict[str, subprocess.Popen] = {}
        self._state_lock = threading.Lock()

    def _build_lock_path(self, build_id: str) -> Path:
        in_ivy = is_ivy_container()
        prefix = ".forge_build_worker_ivy_" if in_ivy else ".forge_build_worker_"
        return self.db_path.parent / f"{prefix}{build_id}.lock"

    def _count_active_build_workers(self) -> set[str]:
        """Return the set of build_ids currently holding an active per-build worker flock for this container."""
        in_ivy = is_ivy_container()
        prefix = ".forge_build_worker_ivy_" if in_ivy else ".forge_build_worker_"
        active_ids: set[str] = set()
        for bid, proc in list(self._active_build_procs.items()):
            if proc.poll() is None:
                active_ids.add(bid)
            else:
                self._active_build_procs.pop(bid, None)
        try:
            for p in self.db_path.parent.glob(f"{prefix}*.lock"):
                bid = p.name[len(prefix):-len(".lock")]
                if _is_build_worker_lock_held(p):
                    active_ids.add(bid)
        except Exception:
            pass
        return active_ids

    def _effective_max_builds(self) -> int:
        if _is_prod_forge_env(self.db_path):
            if _get_current_1m_load() >= FORGE_LOAD_SHED_THRESHOLD:
                return min(self.max_parallel_builds, 1)
            cap = self.max_parallel_builds
            if _get_available_ram_mb() < FORGE_MIN_AVAILABLE_RAM_MB:
                cap = min(cap, 2)
            if _has_active_interactive_turns():
                cap = min(cap, ACTIVE_CHAT_MAX_PARALLEL_BUILDS)
            return cap
        return self.max_parallel_builds

    def _effective_max_chunks(self) -> int:
        if _is_prod_forge_env(self.db_path):
            if _get_current_1m_load() >= FORGE_LOAD_SHED_THRESHOLD:
                return min(self.max_parallel_chunks, 1)
            if _get_available_ram_mb() < FORGE_MIN_AVAILABLE_RAM_MB:
                return min(self.max_parallel_chunks, 1)
            if _has_active_interactive_turns():
                return min(self.max_parallel_chunks, ACTIVE_CHAT_MAX_PARALLEL_CHUNKS)
        return self.max_parallel_chunks

    def should_execute_builds(self) -> bool:
        """Return True when this container should execute FORGE builds/chunks, or False when Zero delegates to Vulcan."""
        try:
            from tools.bridge_state import is_vulcan_agent, is_vulcan_delegated
            if is_vulcan_agent():
                return True
            if is_vulcan_delegated() and not is_ivy_container():
                return False
        except Exception:
            role = os.getenv("AGENT_ROLE", "").strip().lower()
            if role == "vulcan":
                return True
            if os.getenv("VULCAN_DELEGATED", "").strip().lower() in {"1", "true", "yes"} and not is_ivy_container():
                return False
        return True

    def _record_vulcan_heartbeat(self) -> None:
        """Record a Vulcan supervisor heartbeat timestamp to /workspace/data/vulcan_heartbeat.json."""
        try:
            from tools.bridge_state import is_vulcan_agent
            is_vulc = is_vulcan_agent()
        except Exception:
            is_vulc = os.getenv("AGENT_ROLE", "").strip().lower() == "vulcan"
        if not is_vulc:
            return
        hb_path = DATA_DIR / "vulcan_heartbeat.json"
        try:
            hb_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "timestamp": time.time(),
                "agent_role": "vulcan",
                "channel_id": FORGE_CHANNEL_ID,
                "active_builds": sorted(self._count_active_build_workers()),
            }
            hb_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _heal_db_and_backfill_widgets(self) -> list[str]:
        """Ensure the FORGE SQLite database is healthy and backfill missing #forge cards for queued/running builds."""
        backfilled: list[str] = []
        try:
            init_forge_db(self.db_path)
        except Exception as e:
            print(f"[FORGE] Warning healing DB in ForgeSupervisor: {e}", file=sys.stderr)
            return backfilled

        if not _is_prod_forge_env(self.db_path):
            return backfilled

        try:
            grace_cutoff = time.time() - _WIDGET_BACKFILL_GRACE_SECONDS
            with get_db_connection(self.db_path) as conn:
                missing_rows = conn.execute(
                    "SELECT id FROM forge_builds WHERE status IN ('queued', 'running') AND (forge_message_id IS NULL OR forge_message_id = 0) AND created_at <= ? ORDER BY created_at ASC",
                    (grace_cutoff,),
                ).fetchall()
            for r in missing_rows:
                bid = r["id"]
                msg_id = post_or_update_build_widget(bid, db_path=self.db_path)
                if msg_id:
                    backfilled.append(bid)
        except Exception as e:
            print(f"[FORGE] Warning backfilling missing build widgets: {e}", file=sys.stderr)
        return backfilled

    def tick_sync(self) -> dict:
        """Synchronous housekeeping tick: expire stale decisions, prune 1h completed #forge cards, sync header, dispatch SDK tasks, and advance queued builds."""
        try:
            self._record_vulcan_heartbeat()
        except Exception:
            pass
        try:
            from tools.bridge_state import reap_stale_in_flight_entries
            reap_stale_in_flight_entries()
        except Exception:
            pass

        backfilled_widgets = self._heal_db_and_backfill_widgets()

        expired: list[str] = []
        try:
            expired = expire_stale_decisions(db_path=self.db_path)
        except Exception as e:
            print(f"[FORGE] Warning in expire_stale_decisions: {e}", file=sys.stderr)

        pruned_widgets = 0
        try:
            pruned_widgets = prune_completed_build_widgets(db_path=self.db_path)
        except Exception as e:
            print(f"[FORGE] Warning in prune_completed_build_widgets: {e}", file=sys.stderr)

        try:
            sync_forge_channel_header(db_path=self.db_path)
        except Exception as e:
            print(f"[FORGE] Warning in sync_forge_channel_header: {e}", file=sys.stderr)

        dispatched_sdk = []
        try:
            from tools.task_settle import check_and_dispatch_completed_tasks
            dispatched_sdk = check_and_dispatch_completed_tasks()
        except Exception:
            pass

        spawned_builds: list[str] = []
        try:
            if self.should_execute_builds():
                while len(self._count_active_build_workers()) < self._effective_max_builds():
                    b_id = self.maybe_spawn_next_build_worker()
                    if not b_id:
                        break
                    spawned_builds.append(b_id)
        except Exception as e:
            print(f"[FORGE] Warning spawning build worker in tick_sync: {e}", file=sys.stderr)

        return {
            "expired_decisions": expired,
            "pruned_widgets": pruned_widgets,
            "backfilled_widgets": backfilled_widgets,
            "dispatched_sdk_tasks": len(dispatched_sdk),
            "spawned_build": spawned_builds[0] if spawned_builds else None,
            "spawned_builds": spawned_builds,
        }

    def maybe_spawn_next_build_worker(self) -> Optional[str]:
        """If a build for this container is queued/running in SQLite and active build workers < max_parallel_builds, spawn a detached worker."""
        if not self.should_execute_builds():
            return None
        active_ids = self._count_active_build_workers()
        if len(active_ids) >= self._effective_max_builds():
            return None

        if _is_prod_forge_env(self.db_path) and _get_current_1m_load() >= FORGE_LOAD_SHED_THRESHOLD:
            if len(active_ids) >= 1 or _has_active_interactive_turns():
                return None

        in_ivy = is_ivy_container()
        with get_db_connection(self.db_path) as conn:
            if in_ivy:
                rows = conn.execute(
                    "SELECT id FROM forge_builds WHERE status IN ('queued', 'running') AND origin_channel_id = ? ORDER BY created_at ASC, rowid ASC",
                    (BASEBALL_CHANNEL_ID,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM forge_builds WHERE status IN ('queued', 'running') AND origin_channel_id != ? ORDER BY created_at ASC, rowid ASC",
                    (BASEBALL_CHANNEL_ID,),
                ).fetchall()

        target_build_id: Optional[str] = None
        earlier_incomplete_ids: set[str] = set(active_ids)
        for r in rows:
            cand_id = r["id"]
            if cand_id in active_ids or _is_build_worker_lock_held(self._build_lock_path(cand_id)):
                earlier_incomplete_ids.add(cand_id)
                continue
            if _build_overlaps_earlier_builds(cand_id, earlier_incomplete_ids, db_path=self.db_path):
                # Hold overlapping follow-up build in queued state until earlier build finishes and merges
                earlier_incomplete_ids.add(cand_id)
                continue
            target_build_id = cand_id
            break

        if not target_build_id:
            return None

        FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = FORGE_LOGS_DIR / f"build-{target_build_id}.log"
        with open(log_path, "a", encoding="utf-8") as lf_out:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "_build_worker", target_build_id, "--db-path", str(self.db_path)],
                cwd=str(WORKSPACE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=lf_out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                preexec_fn=_apply_low_priority if hasattr(os, "nice") else None,
            )
        self._active_build_procs[target_build_id] = proc
        return target_build_id

    def run_carbon_preflight_review(
        self,
        build_id: str,
        build: sqlite3.Row | dict,
        chunks: list[sqlite3.Row | dict],
    ) -> bool:
        """Run an automated Gemini 4 Carbon (High) pre-flight spec review and refinement step (fail-open)."""
        FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
        marker_path = FORGE_LOGS_DIR / f"preflight-{build_id}.done"
        if marker_path.exists():
            return False

        pending_chunks = [
            c for c in chunks if str(_row_get(c, "status") or "pending").strip().lower() == "pending"
        ]
        if not pending_chunks:
            return False

        build_log_path = FORGE_LOGS_DIR / f"build-{build_id}.log"

        def _log_preflight(msg: str) -> None:
            try:
                FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
                with open(build_log_path, "a", encoding="utf-8") as lf:
                    lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}] [Carbon Pre-Flight] {msg}\n")
                    lf.flush()
            except Exception:
                pass

        first_pending_id = str(_row_get(pending_chunks[0], "id") or "")
        if first_pending_id:
            try:
                with self._state_lock, get_db_connection(self.db_path) as conn:
                    conn.execute(
                        "UPDATE forge_chunks SET live_status = ? WHERE id = ?",
                        ("Carbon (High) pre-flight spec review...", first_pending_id),
                    )
                    conn.execute(
                        "UPDATE forge_builds SET updated_at = ? WHERE id = ?",
                        (time.time(), build_id),
                    )
            except Exception:
                pass
        try:
            post_or_update_build_widget(build_id, db_path=self.db_path)
        except Exception:
            pass

        preflight_ok = False
        start_ts = time.time()
        try:
            prompt = _build_carbon_preflight_prompt(build_id, build, chunks)
            repo_str = str(_row_get(build, "repo") or WORKSPACE_DIR).strip() or str(WORKSPACE_DIR)
            repo_dir = Path(repo_str).resolve()
            if not repo_dir.exists():
                repo_dir = WORKSPACE_DIR

            agy_cmd = [
                "/usr/local/bin/agy",
                f"--add-dir={repo_dir}",
                f"-p={prompt}",
                "--output-format=stream-json",
                "--dangerously-skip-permissions",
                f"--model={PREFLIGHT_ARCHITECT_MODEL}",
            ]
            preflight_env = os.environ.copy()
            preflight_env["FORGE_WORKER_ACTIVE"] = "1"

            proc_res = subprocess.run(
                agy_cmd,
                cwd=str(repo_dir),
                env=preflight_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=90,
            )
            elapsed_s = max(0.0, time.time() - start_ts)

            stream_raw = (proc_res.stdout or "").strip() or (proc_res.stderr or "").strip()
            assistant_text, preflight_conv_id = _extract_stream_json_assistant_text(stream_raw)

            if proc_res.returncode != 0:
                err_tail = ((proc_res.stdout or "") + "\n" + (proc_res.stderr or "")).strip()[-400:]
                _log_preflight(
                    f"Fail-open: agy exited with code {proc_res.returncode} in {elapsed_s:.1f}s: {err_tail}"
                )
                return False

            try:
                preflight_tok = record_forge_telemetry(
                    build_id=build_id,
                    chunk_id="preflight",
                    conv_id=preflight_conv_id,
                    model=PREFLIGHT_ARCHITECT_MODEL,
                    role="preflight_architect",
                    elapsed_s=elapsed_s,
                )
                update_chunk_and_build_tokens(build_id, "preflight", preflight_tok, db_path=self.db_path)
            except Exception as pte:
                _log_preflight(f"Warning: recording preflight telemetry failed: {pte}")

            review_payload = _parse_json_object_from_text(assistant_text)
            if not isinstance(review_payload, dict):
                _log_preflight(
                    f"Fail-open: unable to parse JSON payload from response ({len(assistant_text)} chars)."
                )
                return False

            refined_count = apply_carbon_preflight_refinements(build_id, review_payload, db_path=self.db_path)
            summary = str(review_payload.get("summary") or "").strip() or "(no summary provided)"
            _log_preflight(
                f"Completed in {elapsed_s:.1f}s (model={PREFLIGHT_ARCHITECT_MODEL}, refined_chunks={refined_count}): {summary}"
            )
            preflight_ok = True
            return True
        except subprocess.TimeoutExpired:
            _log_preflight(f"Fail-open: pre-flight review timed out after {time.time() - start_ts:.1f}s (limit=90s).")
            return False
        except Exception as exc:
            _log_preflight(f"Fail-open: pre-flight review raised exception: {exc}")
            return False
        finally:
            try:
                marker_path.write_text(
                    json.dumps({"build_id": build_id, "ok": preflight_ok, "timestamp": time.time()}) + "\n",
                    encoding="utf-8",
                )
            except Exception:
                pass

    def run_build_pipeline(self, build_id: str) -> bool:
        """Execute pending chunks for `build_id` with up to `max_parallel_chunks` concurrent Vulcan worktree workers."""
        lock_path = self._build_lock_path(build_id)
        lock_fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            lock_fh.close()
            return False

        dispatched_any_chunk = False
        try:
            with get_db_connection(self.db_path) as conn:
                build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
                if not build or build["status"] in ("cancelled", "failed", "completed"):
                    return False
                # Reclaim any orphaned 'running' or 'verifying' chunks left behind by a previously
                # interrupted worker process; we now hold the exclusive per-build flock.
                conn.execute(
                    "UPDATE forge_chunks SET status = 'pending', live_status = 'Reclaimed after worker interruption' WHERE build_id = ? AND status IN ('running', 'verifying')",
                    (build_id,),
                )
                chunks = conn.execute(
                    "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
                    (build_id,),
                ).fetchall()

            # Initialize release branch for each distinct repo in the build if no chunks have merged yet
            any_merged = any(c["status"] == "merged" for c in chunks)
            if not any_merged:
                repos_seen: set[Path] = set()
                for c in chunks:
                    eff_r = Path((c["repo"] if "repo" in c.keys() and c["repo"] else build["repo"]) or "/workspace").resolve()
                    repos_seen.add(eff_r)
                for r_dir in repos_seen:
                    git_lk = _acquire_repo_git_lock(r_dir)
                    try:
                        def_br = _get_repo_default_branch(r_dir)
                        staging_ref = f"forge/release-{build_id}"
                        start_ref = _prepare_clean_repo_and_sync_base(r_dir, def_br)
                        subprocess.run(["git", "branch", "-f", staging_ref, start_ref], cwd=str(r_dir), capture_output=True, timeout=10)
                    finally:
                        _release_file_lock(git_lk)

                if _is_prod_forge_env(self.db_path):
                    for r_dir in repos_seen:
                        auth_ok, auth_err = _preflight_check_remote_push_auth(r_dir)
                        if not auth_ok:
                            try:
                                FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
                                with open(FORGE_LOGS_DIR / f"build-{build_id}.log", "a", encoding="utf-8") as elf:
                                    elf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}] {auth_err}\n")
                            except Exception:
                                pass
                            now_fail = time.time()
                            with get_db_connection(self.db_path) as conn:
                                conn.execute(
                                    "UPDATE forge_chunks SET status = 'failed', last_error = ?, completed_at = ? WHERE build_id = ? AND status != 'merged'",
                                    (auth_err, now_fail, build_id),
                                )
                                conn.execute(
                                    "UPDATE forge_builds SET status = 'failed', updated_at = ? WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                                    (now_fail, build_id),
                                )
                            post_or_update_build_widget(build_id, db_path=self.db_path)
                            sync_forge_channel_header(db_path=self.db_path)
                            dispatch_build_failure_to_origin(build_id, db_path=self.db_path)
                            return False

                if _is_prod_forge_env(self.db_path) and should_run_carbon_preflight(build, chunks):
                    try:
                        self.run_carbon_preflight_review(build_id, build, chunks)
                    except Exception as pf_exc:
                        print(f"[FORGE] Warning in Carbon pre-flight review for {build_id}: {pf_exc}", file=sys.stderr)

            active_futures: dict[Any, sqlite3.Row] = {}
            failed_pipeline = False

            with ThreadPoolExecutor(max_workers=self.max_parallel_chunks) as pool:
                while True:
                    with get_db_connection(self.db_path) as conn:
                        build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
                        if not build or build["status"] in ("cancelled", "failed", "completed"):
                            failed_pipeline = build is None or build["status"] != "completed"
                            break
                        all_chunks = conn.execute(
                            "SELECT * FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
                            (build_id,),
                        ).fetchall()

                    unmerged = [c for c in all_chunks if c["status"] != "merged"]
                    if not unmerged and not active_futures:
                        with get_db_connection(self.db_path) as conn:
                            conn.execute(
                                "UPDATE forge_builds SET status = 'completed', updated_at = ? WHERE id = ?",
                                (time.time(), build_id),
                            )
                        plan_meta = _parse_json_value(_row_get(build, "plan_json"), {})
                        if isinstance(plan_meta, dict) and str(plan_meta.get("ro_preserved_branch") or "").strip():
                            post_or_update_build_widget(build_id, db_path=self.db_path)
                            dispatch_build_handoff_to_origin(build_id, db_path=self.db_path)
                            return True
                        eff_r = (chunks[0]["repo"] if chunks and "repo" in chunks[0].keys() and chunks[0]["repo"] else build["repo"]) or "/workspace"
                        _propagate_build_branches(eff_r, f"forge/release-{build_id}", build)
                        post_or_update_build_widget(build_id, db_path=self.db_path)
                        dispatch_build_completion_to_origin(build_id, db_path=self.db_path)
                        return True

                    in_flight_ids = {r["id"] for r in active_futures.values()}
                    running_rows = [c for c in all_chunks if c["id"] in in_flight_ids]
                    eff_max_chunks = self._effective_max_chunks()

                    for cand in all_chunks:
                        if len(active_futures) >= eff_max_chunks:
                            break
                        if cand["status"] != "pending" or cand["id"] in in_flight_ids:
                            continue
                        if _chunks_are_eligible_in_parallel(cand, all_chunks, running_rows):
                            dispatched_any_chunk = True
                            fut = pool.submit(self.execute_chunk_in_worktree, build_id, cand)
                            active_futures[fut] = cand
                            in_flight_ids.add(cand["id"])
                            running_rows.append(cand)

                    if not active_futures:
                        pending_remaining = [c for c in all_chunks if c["status"] == "pending"]
                        if pending_remaining:
                            merged_indices = {int(c["chunk_index"]) for c in all_chunks if c["status"] == "merged"}
                            blocked_details = []
                            for pc in pending_remaining:
                                deps_raw = pc["depends_on_json"] if "depends_on_json" in pc.keys() else "[]"
                                try:
                                    deps = sorted(int(x) for x in json.loads(deps_raw or "[]"))
                                except Exception:
                                    deps = []
                                unmet = [d for d in deps if d not in merged_indices]
                                blocked_details.append(f"chunk {pc['chunk_index']} ({pc['id']}) unmet_deps={unmet}")
                            dep_err = (
                                "Build pipeline stalled: remaining pending chunks have unmet or cyclic depends_on dependencies "
                                f"({'; '.join(blocked_details)})"
                            )
                            try:
                                FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
                                with open(FORGE_LOGS_DIR / f"build-{build_id}.log", "a", encoding="utf-8") as elf:
                                    elf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}] {dep_err}\n")
                            except Exception:
                                pass
                            now_fail = time.time()
                            with get_db_connection(self.db_path) as conn:
                                for pc in pending_remaining:
                                    conn.execute(
                                        "UPDATE forge_chunks SET status = 'failed', last_error = ?, completed_at = ? WHERE id = ? AND status = 'pending'",
                                        (dep_err, now_fail, pc["id"]),
                                    )
                                conn.execute(
                                    "UPDATE forge_builds SET status = 'failed', updated_at = ? WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                                    (now_fail, build_id),
                                )
                            post_or_update_build_widget(build_id, db_path=self.db_path)
                            dispatch_build_failure_to_origin(build_id, db_path=self.db_path)
                            failed_pipeline = True
                        elif any(c["status"] in ("failed", "cancelled") for c in unmerged):
                            with get_db_connection(self.db_path) as conn:
                                conn.execute(
                                    "UPDATE forge_builds SET status = 'failed', updated_at = ? WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                                    (time.time(), build_id),
                                )
                            post_or_update_build_widget(build_id, db_path=self.db_path)
                            failed_pipeline = True
                        break

                    done, _ = wait(list(active_futures.keys()), return_when=FIRST_COMPLETED)
                    for fut in done:
                        cand_Done = active_futures.pop(fut, None)
                        try:
                            ok = fut.result()
                        except Exception as fut_exc:
                            ok = False
                            try:
                                err_log_path = FORGE_LOGS_DIR / f"build-{build_id}.log"
                                with open(err_log_path, "a", encoding="utf-8") as elf:
                                    elf.write(
                                        f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}] "
                                        f"Unhandled exception in chunk worker {cand_Done['id'] if cand_Done else build_id}: {fut_exc!r}\n"
                                    )
                            except Exception:
                                pass
                        if not ok:
                            failed_pipeline = True

                    if failed_pipeline:
                        # Wait for any remaining in-flight chunks to finish cleanly before exiting
                        for rem_fut in list(active_futures.keys()):
                            try:
                                rem_fut.result()
                            except Exception:
                                pass
                        return False

            return not failed_pipeline
        finally:
            _release_file_lock(lock_fh)
            if dispatched_any_chunk and _is_prod_forge_env(self.db_path):
                try:
                    self.maybe_spawn_next_build_worker()
                except Exception:
                    pass

    def execute_chunk_in_worktree(self, build_id: str, chunk_row: sqlite3.Row) -> bool:
        """Execute a single FORGE chunk inside an isolated git worktree with Maker-Checker verification."""
        chunk_id = chunk_row["id"]
        chunk_idx = int(chunk_row["chunk_index"])
        with self._state_lock, get_db_connection(self.db_path) as conn:
            build = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
            if not build or build["status"] in ("cancelled", "failed"):
                return False
            conn.execute(
                "UPDATE forge_builds SET status = 'running', updated_at = ? WHERE id = ?",
                (time.time(), build_id),
            )
            conn.execute(
                "UPDATE forge_chunks SET status = 'running', started_at = ? WHERE id = ?",
                (time.time(), chunk_id),
            )

        post_or_update_build_widget(build_id, db_path=self.db_path)

        effective_repo = (chunk_row["repo"] if "repo" in chunk_row.keys() and chunk_row["repo"] else build["repo"]) or "/workspace"
        repo_dir = Path(effective_repo).resolve()
        default_branch = _get_repo_default_branch(repo_dir)
        wt_root = get_forge_worktree_root()
        try:
            wt_root.mkdir(parents=True, exist_ok=True)
            wt_dir = get_chunk_worktree_dir(chunk_id)
        except OSError:
            wt_dir = Path(f"/tmp/forge-wt-{chunk_id}")
        ch_target_branch = str(
            (chunk_row["target_branch"] if ("target_branch" in chunk_row.keys() and chunk_row["target_branch"]) else "")
            or ""
        ).strip()
        branch_name = ch_target_branch if ch_target_branch else f"forge/{build_id}-c{chunk_idx}"
        staging_ref = f"forge/release-{build_id}"

        base_ref = staging_ref
        build_log_path = FORGE_LOGS_DIR / f"build-{build_id}.log"

        def _log_build(msg: str) -> None:
            try:
                FORGE_LOGS_DIR.mkdir(parents=True, exist_ok=True)
                with open(build_log_path, "a", encoding="utf-8") as lf:
                    lf.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}] {msg}\n")
                    lf.flush()
            except Exception:
                pass

        prohibited = json.loads(chunk_row["prohibited_files_json"] or "[]")
        target_files = json.loads(chunk_row["target_files_json"] or "[]")

        def _ensure_chunk_worktree(force_recreate: bool = False) -> None:
            preserved_files: dict[str, bytes] = {}
            if not force_recreate and wt_dir.exists() and (wt_dir / ".git").exists():
                wt_ok = False
                try:
                    rev_chk = subprocess.run(
                        ["git", "rev-parse", "--is-inside-work-tree"],
                        cwd=str(wt_dir),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    wt_ok = rev_chk.returncode == 0 and rev_chk.stdout.strip() == "true"
                except Exception:
                    wt_ok = False
                if wt_ok:
                    _ensure_worktree_ui_node_modules(wt_dir, repo_dir=repo_dir)
                    return
                _log_build(
                    f"Worktree gitdir integrity check failed for {wt_dir}; recreating worktree while preserving modified target files."
                )
                for tf in target_files:
                    tf_rel = str(tf or "").strip().lstrip("/")
                    if not tf_rel:
                        continue
                    tf_path = wt_dir / tf_rel
                    try:
                        if tf_path.is_file():
                            preserved_files[tf_rel] = tf_path.read_bytes()
                    except OSError:
                        pass
            git_lk = _acquire_repo_git_lock(repo_dir)
            try:
                latest_def_ref = _prepare_clean_repo_and_sync_base(repo_dir, default_branch)
                chk_stg = subprocess.run(["git", "rev-parse", "--verify", staging_ref], cwd=str(repo_dir), capture_output=True, timeout=10)
                if chk_stg.returncode != 0:
                    subprocess.run(["git", "branch", "-f", staging_ref, latest_def_ref], cwd=str(repo_dir), capture_output=True, timeout=10)
                else:
                    stg_is_anc = subprocess.run(
                        ["git", "merge-base", "--is-ancestor", staging_ref, latest_def_ref],
                        cwd=str(repo_dir),
                        capture_output=True,
                        timeout=10,
                    )
                    if stg_is_anc.returncode == 0:
                        subprocess.run(["git", "branch", "-f", staging_ref, latest_def_ref], cwd=str(repo_dir), capture_output=True, timeout=10)

                _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)

                br_exists = subprocess.run(
                    ["git", "rev-parse", "--verify", branch_name],
                    cwd=str(repo_dir),
                    capture_output=True,
                    timeout=10,
                ).returncode == 0

                if ch_target_branch and br_exists:
                    wt_res = subprocess.run(
                        ["git", "worktree", "add", "--force", "--force", str(wt_dir), branch_name],
                        cwd=str(repo_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                else:
                    wt_res = subprocess.run(
                        ["git", "worktree", "add", "--force", "--force", "-B", branch_name, str(wt_dir), base_ref],
                        cwd=str(repo_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                if wt_res.returncode != 0:
                    wt_res = subprocess.run(
                        ["git", "worktree", "add", "--force", "--force", "-B", branch_name, str(wt_dir), "HEAD"],
                        cwd=str(repo_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                if not wt_dir.exists():
                    raise RuntimeError(
                        f"git worktree add failed for {wt_dir} (rc={wt_res.returncode}): {(wt_res.stderr or '').strip()}"
                    )

                # Immediately lock this worktree so peer container boot reconciliation never prunes its .git/worktrees metadata
                subprocess.run(
                    ["git", "worktree", "lock", "--reason", f"forge-active-{build_id}", str(wt_dir)],
                    cwd=str(repo_dir),
                    capture_output=True,
                    timeout=10,
                )

                # Clean untracked files in worktree immediately so no uncommitted test files bleed
                subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=str(wt_dir), capture_output=True, timeout=10)
                subprocess.run(["git", "clean", "-fd"], cwd=str(wt_dir), capture_output=True, timeout=10)

                def_is_anc = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", latest_def_ref, branch_name],
                    cwd=str(repo_dir),
                    capture_output=True,
                    timeout=10,
                )
                if def_is_anc.returncode != 0 and wt_dir.exists() and not ch_target_branch:
                    rb_init = subprocess.run(
                        ["git", "rebase", latest_def_ref],
                        cwd=str(wt_dir),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if rb_init.returncode != 0:
                        subprocess.run(["git", "rebase", "--abort"], cwd=str(wt_dir), capture_output=True, timeout=10)

                _record_worktree_base_head(wt_dir)
                _ensure_worktree_ui_node_modules(wt_dir, repo_dir=repo_dir)
                for tf_rel, raw_bytes in preserved_files.items():
                    try:
                        dst_path = wt_dir / tf_rel
                        dst_path.parent.mkdir(parents=True, exist_ok=True)
                        dst_path.write_bytes(raw_bytes)
                    except OSError:
                        pass
            finally:
                _release_file_lock(git_lk)

        _ensure_chunk_worktree(force_recreate=True)

        max_attempts = 3
        rejected_models: set[str] = set()
        fallback_override_model: Optional[str] = None

        for attempt in range(1, max_attempts + 1):
            _ensure_chunk_worktree(force_recreate=not wt_dir.exists())
            worker_exc: Optional[Exception] = None
            worker_conv_id: Optional[str] = None
            start_ts = time.time()
            tail_lines: list[str] = []
            step_cnt = 0
            model = DEFAULT_WORKER_MODEL
            fallback_override_model = None

            for _model_try in range(3):
                base_model = chunk_row["worker_model"] or DEFAULT_WORKER_MODEL
                model = (
                    fallback_override_model
                    if fallback_override_model
                    else resolve_worker_model_for_attempt(
                        base_model,
                        attempt=attempt,
                        max_attempts=max_attempts,
                    )
                )
                if model in rejected_models:
                    model = resolve_worker_model_fallback(
                        model,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        rejected_models=rejected_models,
                    )
                with self._state_lock, get_db_connection(self.db_path) as conn:
                    conn.execute(
                        "UPDATE forge_chunks SET attempt_count = ?, worker_model = ?, status = 'running', live_status = ? WHERE id = ? AND status != 'merged'",
                        (attempt, model, f"Booting Vulcan ({model})...", chunk_id),
                    )
                post_or_update_build_widget(build_id, db_path=self.db_path)
                _log_build(
                    f"[Attempt {attempt}/{max_attempts}] Starting chunk {chunk_id} (index {chunk_idx}: '{chunk_row['title']}') model={model}"
                )

                prompt = format_chunk_prompt(build_id, chunk_idx, db_path=self.db_path, worktree_dir=str(wt_dir))
                agy_cmd = _build_low_priority_prefix() + [
                    "/usr/local/bin/agy",
                    f"--add-dir={wt_dir}",
                    f"-p={prompt}",
                    "--output-format=stream-json",
                    "--dangerously-skip-permissions",
                    "--print-timeout=4h",
                    f"--model={model}",
                ]
                profile_snapshot = stage_vulcan_worktree_profile(
                    wt_dir,
                    repo_dir=repo_dir,
                    target_files=target_files,
                    origin_channel_id=int(build["origin_channel_id"]) if build["origin_channel_id"] else None,
                )
                worker_exc = None
                worker_conv_id = None
                start_ts = time.time()
                tail_lines = []
                step_cnt = 0
                last_widget_patch = start_ts
                last_activity_ts = [start_ts]
                timed_out_reason: list[Optional[str]] = [None]
                ret_code = 0
                try:
                    vulcan_env = os.environ.copy()
                    vulcan_env["FORGE_WORKER_ACTIVE"] = "1"
                    vulcan_env["FORGE_PROHIBITED_FILES"] = json.dumps(prohibited)
                    vulcan_env["FORGE_BUILD_ID"] = str(build_id)
                    vulcan_env["FORGE_CHUNK_ID"] = str(chunk_id)
                    vulcan_env["FORGE_CHUNK_WORKTREE"] = os.path.normpath(os.path.abspath(str(wt_dir)))
                    proc = subprocess.Popen(
                        agy_cmd,
                        cwd=str(wt_dir),
                        env=vulcan_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1,
                        start_new_session=True,
                    )
                    watchdog_stop = threading.Event()

                    def _chunk_watchdog() -> None:
                        while not watchdog_stop.wait(0.15):
                            if proc.poll() is not None:
                                return
                            now_w = time.time()
                            if (now_w - start_ts) > CHUNK_WORKER_TIMEOUT_SECONDS:
                                timed_out_reason[0] = (
                                    f"Chunk worker exceeded {int(CHUNK_WORKER_TIMEOUT_SECONDS)}s execution timeout"
                                )
                                _kill_process_group(proc)
                                return
                            if (now_w - last_activity_ts[0]) > CHUNK_SILENT_STALL_TIMEOUT_SECONDS:
                                timed_out_reason[0] = (
                                    f"Chunk worker stalled silently with zero stdout output for "
                                    f"{int(CHUNK_SILENT_STALL_TIMEOUT_SECONDS)}s"
                                )
                                _kill_process_group(proc)
                                return

                    wd_thread = threading.Thread(target=_chunk_watchdog, daemon=True)
                    wd_thread.start()
                    try:
                        if proc.stdout:
                            try:
                                for raw_line in proc.stdout:
                                    now_ts = time.time()
                                    last_activity_ts[0] = now_ts
                                    tail_lines.append(raw_line)
                                    if len(tail_lines) > 80:
                                        tail_lines.pop(0)
                                    if not worker_conv_id and "conversation_id" in raw_line:
                                        try:
                                            line_obj = json.loads(raw_line.strip())
                                            if isinstance(line_obj, dict):
                                                worker_conv_id = (
                                                    line_obj.get("conversation_id")
                                                    or (line_obj.get("result") or {}).get("conversation_id")
                                                )
                                        except Exception:
                                            pass
                                    status_str, step_cnt = extract_live_chunk_telemetry(raw_line, step_count=step_cnt)
                                    if status_str and (now_ts - last_widget_patch >= 12.0 or step_cnt == 1):
                                        last_widget_patch = now_ts
                                        with self._state_lock, get_db_connection(self.db_path) as conn:
                                            conn.execute(
                                                "UPDATE forge_chunks SET live_status = ? WHERE id = ?",
                                                (status_str[:220], chunk_id),
                                            )
                                            conn.execute(
                                                "UPDATE forge_builds SET updated_at = ? WHERE id = ?",
                                                (now_ts, build_id),
                                            )
                                        post_or_update_build_widget(build_id, db_path=self.db_path)
                            except (ValueError, OSError):
                                if not timed_out_reason[0]:
                                    raise
                    finally:
                        watchdog_stop.set()
                        wd_thread.join(timeout=1.0)

                    if timed_out_reason[0]:
                        tail_last_15 = "".join(tail_lines[-15:]).rstrip()
                        _log_build(
                            f"[Attempt {attempt}/{max_attempts}] Worker timed out: {timed_out_reason[0]} (steps: {step_cnt})\n"
                            f"Tail lines (last 15):\n{tail_last_15}"
                        )
                        raise TimeoutError(timed_out_reason[0])
                    ret_code = proc.wait(timeout=30)
                    tail_last_15 = "".join(tail_lines[-15:]).rstrip()
                    _log_build(
                        f"[Attempt {attempt}/{max_attempts}] Worker finished with exit code {ret_code} (steps: {step_cnt})\n"
                        f"Tail lines (last 15):\n{tail_last_15}"
                    )
                    if ret_code != 0:
                        err_msg = "".join(tail_lines).strip() or f"agy exited {ret_code}"
                        with self._state_lock, get_db_connection(self.db_path) as conn:
                            conn.execute("UPDATE forge_chunks SET last_error = ? WHERE id = ?", (err_msg[-1500:], chunk_id))
                except Exception as e:
                    worker_exc = e
                    if not timed_out_reason[0]:
                        tail_last_15 = "".join(tail_lines[-15:]).rstrip()
                        _log_build(
                            f"[Attempt {attempt}/{max_attempts}] Worker error: {e} (steps: {step_cnt})\n"
                            f"Tail lines (last 15):\n{tail_last_15}"
                        )
                finally:
                    try:
                        reaped_pids = _reap_worktree_orphan_processes(wt_dir, chunk_id=chunk_id)
                        if reaped_pids:
                            _log_build(
                                f"[Attempt {attempt}/{max_attempts}] Reaped {len(reaped_pids)} orphan process(es) "
                                f"for worktree {wt_dir}: {reaped_pids}"
                            )
                    except Exception as reap_exc:
                        _log_build(
                            f"[Attempt {attempt}/{max_attempts}] Warning: orphan process reap failed for {wt_dir}: {reap_exc}"
                        )
                    restore_vulcan_worktree_profile(wt_dir, profile_snapshot)

                combined_out = "".join(tail_lines).strip()
                if (ret_code != 0 or worker_exc is not None) and is_unrecognized_model_error(
                    f"{combined_out}\n{worker_exc or ''}"
                ):
                    rejected_models.add(model)
                    next_model = resolve_worker_model_fallback(
                        model,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        rejected_models=rejected_models,
                    )
                    if next_model != model and _model_try < 2:
                        fallback_override_model = next_model
                        _log_build(
                            f"[Attempt {attempt}/{max_attempts}] Model '{model}' rejected by agy (is not recognized as a known model); "
                            f"falling back to '{next_model}' without burning an attempt."
                        )
                        continue
                break

            # Record chunk worker invocation telemetry
            worker_elapsed = max(0.0, time.time() - start_ts)
            try:
                worker_tok = record_forge_telemetry(
                    build_id=build_id,
                    chunk_id=chunk_id,
                    conv_id=worker_conv_id,
                    model=model,
                    role="worker",
                    elapsed_s=worker_elapsed,
                )
                update_chunk_and_build_tokens(build_id, chunk_id, worker_tok, db_path=self.db_path)
            except Exception as wte:
                _log_build(f"[Attempt {attempt}/{max_attempts}] Warning: recording worker telemetry failed: {wte}")

            if worker_exc is not None:
                has_dirty_edits = False
                try:
                    st_chk = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=str(wt_dir),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    has_dirty_edits = bool(st_chk.stdout.strip())
                except Exception:
                    has_dirty_edits = False
                if not has_dirty_edits:
                    err_text = str(worker_exc)
                    entry = build_attempt_ledger_entry(
                        attempt=attempt,
                        model=model,
                        diff_stat="",
                        err_out=err_text,
                    )
                    with self._state_lock, get_db_connection(self.db_path) as conn:
                        conn.execute("UPDATE forge_chunks SET last_error = ? WHERE id = ?", (err_text, chunk_id))
                        _append_chunk_attempt_ledger(conn, chunk_id, entry)
                    continue

            with self._state_lock, get_db_connection(self.db_path) as conn:
                conn.execute(
                    "UPDATE forge_chunks SET status = 'verifying', live_status = '' WHERE id = ? AND status != 'merged'",
                    (chunk_id,),
                )
            post_or_update_build_widget(build_id, db_path=self.db_path)

            v_start_ts = time.time()
            passed, diff_stat, err_out = verify_chunk_worktree(
                wt_dir,
                chunk_row["verification_cmd"],
                prohibited_files=prohibited,
                target_files=target_files,
                require_changes=True,
            )
            v_elapsed = max(0.0, time.time() - v_start_ts)
            try:
                review_tok = record_forge_telemetry(
                    build_id=build_id,
                    chunk_id=chunk_id,
                    conv_id=None,
                    model=model,
                    role="reviewer",
                    elapsed_s=v_elapsed,
                )
                update_chunk_and_build_tokens(build_id, chunk_id, review_tok, db_path=self.db_path)
            except Exception as rte:
                _log_build(f"[Attempt {attempt}/{max_attempts}] Warning: recording review telemetry failed: {rte}")
            if worker_exc is not None and not passed:
                err_out = f"{worker_exc}\n\nWorktree edits preserved for resume; verification output:\n{err_out}".strip()
            v_status = "PASSED" if passed else "FAILED"
            _log_build(
                f"[Attempt {attempt}/{max_attempts}] verify_chunk_worktree result: {v_status}\n"
                f"Command: {chunk_row['verification_cmd']}\n"
                f"Diff stat: {diff_stat}\n"
                f"Verification output:\n{err_out.strip()}"
            )
            if passed:
                conflict_retry = False
                push_failed_err: Optional[str] = None
                ro_handoff = False
                ro_preserved_branch = ""
                remaining = 1
                pending_finalize_multi_repo = False
                other_repo_dirs: list[Path] = []
                git_lk = _acquire_repo_git_lock(repo_dir)
                try:
                    diff_proc = subprocess.run(
                        ["git", "diff", "--shortstat", "HEAD"],
                        cwd=str(wt_dir),
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if diff_proc.stdout.strip():
                        diff_stat = diff_proc.stdout.strip()
                    subprocess.run(["git", "add", "-A"], cwd=str(wt_dir), capture_output=True, timeout=30)
                    try:
                        commit_proc = subprocess.run(
                            ["git", "commit", "-m", f"feat(forge): {chunk_row['title']} [{chunk_id}]"],
                            cwd=str(wt_dir),
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        if commit_proc.returncode != 0:
                            c_err = f"{commit_proc.stdout}\n{commit_proc.stderr}".strip()
                            c_err_msg = f"git commit / pre-commit hook failed (exit {commit_proc.returncode}):\n{c_err[-1400:]}"
                            _log_build(f"[Attempt {attempt}/{max_attempts}] Git commit failed (code {commit_proc.returncode}): {c_err}")
                            entry = build_attempt_ledger_entry(
                                attempt=attempt,
                                model=model,
                                diff_stat=diff_stat,
                                err_out=c_err_msg,
                            )
                            with self._state_lock, get_db_connection(self.db_path) as conn:
                                conn.execute(
                                    "UPDATE forge_chunks SET last_error = ? WHERE id = ?",
                                    (c_err_msg, chunk_id),
                                )
                                _append_chunk_attempt_ledger(conn, chunk_id, entry)
                            conflict_retry = True
                    except Exception as ce:
                        c_exc_msg = f"git commit failed/timed out: {ce}"
                        _log_build(f"[Attempt {attempt}/{max_attempts}] Git commit exception: {ce}")
                        entry = build_attempt_ledger_entry(
                            attempt=attempt,
                            model=model,
                            diff_stat=diff_stat,
                            err_out=c_exc_msg,
                        )
                        with self._state_lock, get_db_connection(self.db_path) as conn:
                            conn.execute(
                                "UPDATE forge_chunks SET last_error = ? WHERE id = ?",
                                (c_exc_msg, chunk_id),
                            )
                            _append_chunk_attempt_ledger(conn, chunk_id, entry)
                        conflict_retry = True

                    if not conflict_retry:
                        # Resolve verified commit hash in wt_dir
                        wt_head_proc = subprocess.run(
                            ["git", "rev-parse", "HEAD"],
                            cwd=str(wt_dir),
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        wt_head_ref = (
                            wt_head_proc.stdout.strip()
                            if wt_head_proc.returncode == 0 and wt_head_proc.stdout.strip()
                            else branch_name
                        )

                        # If a parallel sibling chunk already advanced base_ref since this worktree branched,
                        # rebase this chunk's commit onto the latest base_ref before fast-forwarding base_ref.
                        anc_chk = subprocess.run(
                            ["git", "merge-base", "--is-ancestor", base_ref, wt_head_ref],
                            cwd=str(repo_dir),
                            capture_output=True,
                            timeout=10,
                        )
                        if anc_chk.returncode != 0:
                            rb_proc = subprocess.run(
                                ["git", "rebase", base_ref],
                                cwd=str(wt_dir),
                                capture_output=True,
                                text=True,
                                timeout=30,
                            )
                            if rb_proc.returncode != 0:
                                subprocess.run(["git", "rebase", "--abort"], cwd=str(wt_dir), capture_output=True, timeout=10)
                                rb_err = f"{rb_proc.stdout}\n{rb_proc.stderr}".strip()
                                err_msg = (
                                    f"Git rebase onto {base_ref} conflicted; aborted cleanly without modifying {base_ref}:\n"
                                    f"{rb_err[-1400:]}"
                                )
                                _log_build(f"[Attempt {attempt}/{max_attempts}] {err_msg}")
                                entry = build_attempt_ledger_entry(
                                    attempt=attempt,
                                    model=model,
                                    diff_stat=diff_stat,
                                    err_out=err_msg,
                                )
                                with self._state_lock, get_db_connection(self.db_path) as conn:
                                    conn.execute(
                                        "UPDATE forge_chunks SET last_error = ? WHERE id = ?",
                                        (err_msg, chunk_id),
                                    )
                                    _append_chunk_attempt_ledger(conn, chunk_id, entry)
                                _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)
                                conflict_retry = True
                            else:
                                wt_head_rec = subprocess.run(
                                    ["git", "rev-parse", "HEAD"],
                                    cwd=str(wt_dir),
                                    capture_output=True,
                                    text=True,
                                    timeout=10,
                                )
                                if wt_head_rec.returncode == 0 and wt_head_rec.stdout.strip():
                                    wt_head_ref = wt_head_rec.stdout.strip()

                    if not conflict_retry:
                        with self._state_lock, get_db_connection(self.db_path) as conn:
                            other_unmerged = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM forge_chunks WHERE build_id = ? AND id != ? AND status != 'merged'",
                                (build_id, chunk_id),
                            ).fetchone()["cnt"]
                            has_stacked_branches = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM forge_chunks WHERE build_id = ? AND target_branch != ''",
                                (build_id,),
                            ).fetchone()["cnt"] > 0

                        final_base_ref = wt_head_ref

                        # If final chunk completed and not targeting stacked PR branches,
                        # sync verified changes into local default_branch cleanly BEFORE advancing base_ref
                        # or marking the chunk/build merged so a conflict never overwrites default_branch or base_ref.
                        if other_unmerged == 0 and not has_stacked_branches:
                            _prepare_clean_repo_and_sync_base(repo_dir, default_branch, before_merge=True)

                            sync_err = ""
                            ro_merge_err = ""
                            ro_paths_detected = _detect_blocking_readonly_merge_paths(
                                repo_dir, default_branch, wt_head_ref
                            )
                            if ro_paths_detected:
                                ro_merge_err = (
                                    "Target commit modifies read-only mount/path(s) in target repo: "
                                    f"{', '.join(ro_paths_detected[:10])}"
                                )

                            if not ro_merge_err:
                                merge_res = _merge_verified_ref_into_default_branch(
                                    repo_dir,
                                    default_branch,
                                    wt_head_ref,
                                    base_ref_label=base_ref,
                                    max_attempts=2,
                                    log_fn=lambda msg: _log_build(f"[Attempt {attempt}/{max_attempts}] {msg}"),
                                )
                                if merge_res["ok"]:
                                    final_base_ref = merge_res["final_ref"]
                                else:
                                    ro_merge_err = merge_res["ro_merge_err"]
                                    sync_err = merge_res["sync_err"]

                            if ro_merge_err:
                                subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(repo_dir), capture_output=True, timeout=10)
                                preserve_res = _preserve_readonly_merge_commit(
                                    repo_dir,
                                    chunk_id,
                                    wt_head_ref,
                                    ro_merge_err,
                                    readonly_paths=ro_paths_detected,
                                )
                                _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)
                                if not preserve_res.get("pushed"):
                                    push_failed_err = str(
                                        preserve_res.get("error_msg")
                                        or f"[NON_RETRYABLE_READONLY_MOUNT] Failed to preserve commit on origin for {chunk_id}"
                                    )
                                    _log_build(f"[Attempt {attempt}/{max_attempts}] {push_failed_err}")
                                    with self._state_lock, get_db_connection(self.db_path) as conn:
                                        conn.execute(
                                            "UPDATE forge_chunks SET last_error = ? WHERE id = ?",
                                            (push_failed_err, chunk_id),
                                        )
                                else:
                                    ro_handoff = True
                                    ro_preserved_branch = str(preserve_res["branch"])
                                    preserved_sha = str(preserve_res["commit_sha"])
                                    preserved_short = str(preserve_res["short_sha"])
                                    preserved_ro_paths = list(preserve_res.get("readonly_paths") or ro_paths_detected or [])
                                    _log_build(
                                        f"[Attempt {attempt}/{max_attempts}] Read-only mount blocked merge into {default_branch}; "
                                        f"preserved verified commit {preserved_short} on origin/{ro_preserved_branch} for Zero handoff."
                                    )
                                    with self._state_lock, get_db_connection(self.db_path) as conn:
                                        conn.execute(
                                            "UPDATE forge_chunks SET status = 'merged', branch_name = ?, diff_stat = ?, completed_at = ?, live_status = '', last_error = '' WHERE id = ?",
                                            (ro_preserved_branch, diff_stat, time.time(), chunk_id),
                                        )
                                        remaining = conn.execute(
                                            "SELECT COUNT(*) AS cnt FROM forge_chunks WHERE build_id = ? AND status != 'merged'",
                                            (build_id,),
                                        ).fetchone()["cnt"]
                                        b_row = conn.execute(
                                            "SELECT plan_json FROM forge_builds WHERE id = ?",
                                            (build_id,),
                                        ).fetchone()
                                        plan_meta = _parse_json_value(_row_get(b_row, "plan_json"), {})
                                        if not isinstance(plan_meta, dict):
                                            plan_meta = {}
                                        plan_meta["ro_preserved_branch"] = ro_preserved_branch
                                        plan_meta["ro_preserved_sha"] = preserved_sha
                                        plan_meta["ro_readonly_paths"] = preserved_ro_paths
                                        plan_meta["default_branch"] = default_branch
                                        plan_meta["ro_preserved_repo"] = str(repo_dir)
                                        plan_meta["ro_preserved_chunk_id"] = chunk_id
                                        if remaining == 0:
                                            conn.execute(
                                                "UPDATE forge_builds SET status = 'completed', plan_json = ?, updated_at = ? WHERE id = ?",
                                                (json.dumps(plan_meta, default=str), time.time(), build_id),
                                            )
                                        else:
                                            conn.execute(
                                                "UPDATE forge_builds SET plan_json = ?, updated_at = ? WHERE id = ?",
                                                (json.dumps(plan_meta, default=str), time.time(), build_id),
                                            )
                            elif sync_err:
                                _log_build(f"[Attempt {attempt}/{max_attempts}] {sync_err}")
                                entry = build_attempt_ledger_entry(
                                    attempt=attempt,
                                    model=model,
                                    diff_stat=diff_stat,
                                    err_out=sync_err,
                                )
                                with self._state_lock, get_db_connection(self.db_path) as conn:
                                    conn.execute(
                                        "UPDATE forge_chunks SET last_error = ? WHERE id = ?",
                                        (sync_err, chunk_id),
                                    )
                                    _append_chunk_attempt_ledger(conn, chunk_id, entry)
                                _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)
                                conflict_retry = True

                    if not conflict_retry and not push_failed_err and not ro_handoff:
                        # Advance base_ref only after confirming no conflict (fast-forward or clean cherry-pick onto default_branch)
                        can_advance_base = (other_unmerged == 0 and not has_stacked_branches) or (
                            subprocess.run(
                                ["git", "merge-base", "--is-ancestor", base_ref, final_base_ref],
                                cwd=str(repo_dir),
                                capture_output=True,
                                timeout=10,
                            ).returncode == 0
                        )
                        if can_advance_base:
                            subprocess.run(
                                ["git", "branch", "-f", base_ref, final_base_ref],
                                cwd=str(repo_dir),
                                capture_output=True,
                                timeout=10,
                            )

                        has_origin = subprocess.run(
                            ["git", "remote", "get-url", "origin"],
                            cwd=str(repo_dir),
                            capture_output=True,
                            timeout=10,
                        ).returncode == 0

                        if ch_target_branch and has_origin:
                            push_failed_err = _push_with_rebase_retry(
                                repo_dir,
                                branch=ch_target_branch,
                                remote="origin",
                                log_fn=lambda m: _log_build(f"[Attempt {attempt}/{max_attempts}] {m}"),
                            )

                        if not push_failed_err and other_unmerged == 0 and not has_stacked_branches and has_origin:
                            push_failed_err = _push_with_rebase_retry(
                                repo_dir,
                                branch=default_branch,
                                remote="origin",
                                log_fn=lambda m: _log_build(f"[Attempt {attempt}/{max_attempts}] {m}"),
                            )
                            if not push_failed_err:
                                subprocess.run(
                                    ["git", "branch", "-f", base_ref, default_branch],
                                    cwd=str(repo_dir),
                                    capture_output=True,
                                    timeout=10,
                                )

                        _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)

                        if not push_failed_err:
                            if other_unmerged == 0 and not has_stacked_branches:
                                # Collect earlier distinct chunk repos so we promote & push them after releasing repo_dir lock.
                                seen_resolved = {repo_dir.resolve()}
                                with self._state_lock, get_db_connection(self.db_path) as conn:
                                    repo_rows = conn.execute(
                                        "SELECT repo FROM forge_chunks WHERE build_id = ? ORDER BY chunk_index ASC",
                                        (build_id,),
                                    ).fetchall()
                                for rr in repo_rows:
                                    raw_r = str((rr["repo"] if rr["repo"] else build["repo"]) or "/workspace").strip()
                                    cand_path = Path(raw_r).resolve()
                                    if cand_path not in seen_resolved and (cand_path / ".git").exists():
                                        seen_resolved.add(cand_path)
                                        other_repo_dirs.append(cand_path)
                                pending_finalize_multi_repo = True
                            else:
                                with self._state_lock, get_db_connection(self.db_path) as conn:
                                    conn.execute(
                                        "UPDATE forge_chunks SET status = 'merged', branch_name = ?, diff_stat = ?, completed_at = ?, live_status = '', last_error = '' WHERE id = ?",
                                        (branch_name, diff_stat, time.time(), chunk_id),
                                    )
                                    remaining = conn.execute(
                                        "SELECT COUNT(*) AS cnt FROM forge_chunks WHERE build_id = ? AND status != 'merged'",
                                        (build_id,),
                                    ).fetchone()["cnt"]
                                    if remaining == 0:
                                        conn.execute(
                                            "UPDATE forge_builds SET status = 'completed', updated_at = ? WHERE id = ?",
                                            (time.time(), build_id),
                                        )
                finally:
                    _release_file_lock(git_lk)

                if pending_finalize_multi_repo and not conflict_retry and not push_failed_err:
                    if other_repo_dirs:
                        other_err = _promote_and_push_other_build_repos(
                            other_repo_dirs,
                            base_ref,
                            build,
                            log_fn=lambda m: _log_build(f"[Attempt {attempt}/{max_attempts}] {m}"),
                        )
                        if other_err:
                            push_failed_err = other_err

                    if not push_failed_err:
                        with self._state_lock, get_db_connection(self.db_path) as conn:
                            conn.execute(
                                "UPDATE forge_chunks SET status = 'merged', branch_name = ?, diff_stat = ?, completed_at = ?, live_status = '', last_error = '' WHERE id = ?",
                                (branch_name, diff_stat, time.time(), chunk_id),
                            )
                            remaining = conn.execute(
                                "SELECT COUNT(*) AS cnt FROM forge_chunks WHERE build_id = ? AND status != 'merged'",
                                (build_id,),
                            ).fetchone()["cnt"]
                            if remaining == 0:
                                conn.execute(
                                    "UPDATE forge_builds SET status = 'completed', updated_at = ? WHERE id = ?",
                                    (time.time(), build_id),
                                )

                        if remaining == 0:
                            _propagate_build_branches(repo_dir, base_ref, build)

                if conflict_retry:
                    continue

                if push_failed_err:
                    with self._state_lock, get_db_connection(self.db_path) as conn:
                        c_cur = conn.execute(
                            "UPDATE forge_chunks SET status = 'failed', completed_at = ?, last_error = ? WHERE id = ? AND status != 'merged'",
                            (time.time(), push_failed_err, chunk_id),
                        )
                        b_cur = conn.execute(
                            "UPDATE forge_builds SET status = 'failed', updated_at = ? WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                            (time.time(), build_id),
                        )
                    if c_cur.rowcount > 0 or b_cur.rowcount > 0:
                        post_or_update_build_widget(build_id, db_path=self.db_path)
                        sync_forge_channel_header(db_path=self.db_path)
                        dispatch_build_failure_to_origin(build_id, db_path=self.db_path)
                    return False

                if ro_handoff:
                    _log_build(
                        f"Chunk {chunk_id} verified and preserved on origin/{ro_preserved_branch} for Zero handoff (diff: {diff_stat})"
                    )
                else:
                    _log_build(f"Chunk {chunk_id} successfully merged into {branch_name} (diff: {diff_stat})")
                post_or_update_build_widget(build_id, db_path=self.db_path)
                sync_forge_channel_header(db_path=self.db_path)
                if remaining == 0:
                    if ro_handoff:
                        dispatch_build_handoff_to_origin(build_id, db_path=self.db_path)
                    else:
                        dispatch_build_completion_to_origin(build_id, db_path=self.db_path)
                return True
            else:
                attempt_diff_stat = diff_stat
                if not attempt_diff_stat and wt_dir.exists():
                    try:
                        ds_proc = subprocess.run(
                            ["git", "diff", "--shortstat", "HEAD"],
                            cwd=str(wt_dir),
                            capture_output=True,
                            text=True,
                            timeout=10,
                        )
                        if ds_proc.returncode == 0 and ds_proc.stdout.strip():
                            attempt_diff_stat = ds_proc.stdout.strip()
                        else:
                            st_proc = subprocess.run(
                                ["git", "status", "--porcelain"],
                                cwd=str(wt_dir),
                                capture_output=True,
                                text=True,
                                timeout=10,
                            )
                            if st_proc.returncode == 0 and st_proc.stdout.strip():
                                changed_cnt = len(st_proc.stdout.strip().splitlines())
                                attempt_diff_stat = f"{changed_cnt} file(s) modified"
                    except Exception:
                        pass
                entry = build_attempt_ledger_entry(
                    attempt=attempt,
                    model=model,
                    diff_stat=attempt_diff_stat,
                    err_out=err_out,
                )
                with self._state_lock, get_db_connection(self.db_path) as conn:
                    conn.execute("UPDATE forge_chunks SET last_error = ? WHERE id = ?", (err_out, chunk_id))
                    ledger = _append_chunk_attempt_ledger(conn, chunk_id, entry)
                non_retryable, nr_reason = is_non_retryable_chunk_failure(err_out, worker_exc=worker_exc)
                if (
                    not non_retryable
                    and worker_exc is None
                    and "Worker produced zero file changes in worktree" in (err_out or "")
                ):
                    try:
                        baseline_ok, _, _ = verify_chunk_worktree(
                            wt_dir,
                            chunk_row["verification_cmd"],
                            prohibited_files=prohibited,
                            target_files=target_files,
                            require_changes=False,
                        )
                        if baseline_ok:
                            non_retryable = True
                            nr_reason = "worker exited cleanly with zero worktree changes while baseline verification already passes"
                    except Exception:
                        pass
                if non_retryable and attempt < max_attempts:
                    _log_build(
                        f"[Attempt {attempt}/{max_attempts}] Non-retryable circuit breaker tripped for chunk {chunk_id}: "
                        f"{nr_reason}. Stopping retries."
                    )
                    break
                if attempt < max_attempts:
                    reg_tripped, reg_reason = detect_attempt_regression_or_stall(ledger)
                    if reg_tripped:
                        breaker_msg = f"[REGRESSION_LOOP_BREAKER] {reg_reason}"
                        _log_build(
                            f"[Attempt {attempt}/{max_attempts}] {breaker_msg} for chunk {chunk_id}. Stopping retries."
                        )
                        updated_err = f"{err_out}\n\n{breaker_msg}".strip() if err_out else breaker_msg
                        with self._state_lock, get_db_connection(self.db_path) as conn:
                            conn.execute("UPDATE forge_chunks SET last_error = ? WHERE id = ?", (updated_err, chunk_id))
                        break

        # Exhausted all attempts
        _log_build(f"Chunk {chunk_id} failed after exhausting all {max_attempts} attempts.")
        git_lk = _acquire_repo_git_lock(repo_dir)
        try:
            _unlock_and_remove_chunk_worktree(repo_dir, wt_dir)
        finally:
            _release_file_lock(git_lk)
        with self._state_lock, get_db_connection(self.db_path) as conn:
            c_cur = conn.execute(
                "UPDATE forge_chunks SET status = 'failed', completed_at = ? WHERE id = ? AND status != 'merged'",
                (time.time(), chunk_id),
            )
            b_cur = conn.execute(
                "UPDATE forge_builds SET status = 'failed', updated_at = ? WHERE id = ? AND status NOT IN ('completed', 'cancelled')",
                (time.time(), build_id),
            )
        if c_cur.rowcount > 0 or b_cur.rowcount > 0:
            post_or_update_build_widget(build_id, db_path=self.db_path)
            sync_forge_channel_header(db_path=self.db_path)
            dispatch_build_failure_to_origin(build_id, db_path=self.db_path)
        return False


forge_supervisor = ForgeSupervisor()


# ---------------------------------------------------------------------------
# 4. Pillar 3: Native Detached Background Job Runner (`forge_jobs`)
# ---------------------------------------------------------------------------

def _get_job_dir(task_id: str) -> Path:
    return TASKS_DIR / task_id


def _is_prod_forge_env(db_path: Optional[Path | str] = None) -> bool:
    """Return True if executing against the production FORGE SQLite DB and TASKS_DIR."""
    try:
        target_db = Path(FORGE_DB_PATH if db_path is None else db_path)
        if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("FORGE_ALLOW_PROD_IN_TESTS") != "1":
            return False
        if _is_temp_path(target_db) or _is_temp_path(FORGE_DB_PATH):
            return False
        return (
            target_db.resolve() == Path(FORGE_DB_PATH).resolve()
            and TASKS_DIR.resolve() == (WORKSPACE_DIR / "data" / "detached_tasks").resolve()
        )
    except Exception:
        return False


def _read_job_meta(task_id: str, db_path: Path | str = FORGE_DB_PATH) -> Optional[dict]:
    """Read job metadata from `forge_jobs` in SQLite (with legacy `meta.json` fallback)."""
    meta_file = _get_job_dir(task_id) / "meta.json"
    meta = None
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute("SELECT * FROM forge_jobs WHERE id = ?", (task_id,)).fetchone()
            if row:
                d = dict(row)
                d["task_id"] = d["id"]
                d["notify_on_success"] = bool(d.get("notify_on_success"))
                d["synthesize"] = bool(d.get("synthesize", 1))
                if meta:
                    for field in ("status", "exit_code", "end_time", "duration_seconds", "forge_message_id", "worker_pid", "child_pid"):
                        if d.get(field) is not None:
                            meta[field] = d[field]
                    return meta
                return d
    except Exception:
        pass
    return meta


def _write_job_meta(task_id: str, meta: dict, db_path: Path | str = FORGE_DB_PATH) -> None:
    """Persist job metadata to `TASKS_DIR/<id>/meta.json` and sync to `forge_jobs` when in production."""
    task_dir = _get_job_dir(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    meta_file = task_dir / "meta.json"
    if meta.get("forge_message_id") is None and meta_file.exists():
        try:
            existing = json.loads(meta_file.read_text(encoding="utf-8"))
            if existing.get("forge_message_id") is not None:
                meta["forge_message_id"] = existing["forge_message_id"]
        except Exception:
            pass
    temp_file = task_dir / "meta.json.tmp"
    temp_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    temp_file.replace(meta_file)

    is_prod_dir = (TASKS_DIR.resolve() == (WORKSPACE_DIR / "data" / "detached_tasks").resolve())
    is_custom_db = (Path(db_path).resolve() != FORGE_DB_PATH.resolve())
    if is_prod_dir or is_custom_db:
        try:
            with get_db_connection(db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO forge_jobs (
                        id, name, command, cwd, channel, timeout, status,
                        worker_pid, child_pid, exit_code, log_file, forge_message_id,
                        notify_on_success, synthesize, start_time, end_time, duration_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        status=excluded.status,
                        worker_pid=excluded.worker_pid,
                        child_pid=excluded.child_pid,
                        exit_code=excluded.exit_code,
                        end_time=excluded.end_time,
                        duration_seconds=excluded.duration_seconds,
                        forge_message_id=COALESCE(excluded.forge_message_id, forge_jobs.forge_message_id)
                    """,
                    (
                        task_id,
                        meta.get("name", "Background Task"),
                        meta.get("command", ""),
                        meta.get("cwd", "/workspace"),
                        str(meta.get("channel", "zero-chat")),
                        int(meta.get("timeout", 3600)),
                        meta.get("status", "starting"),
                        meta.get("worker_pid"),
                        meta.get("child_pid"),
                        meta.get("exit_code"),
                        str(meta.get("log_file", "")),
                        meta.get("forge_message_id"),
                        1 if meta.get("notify_on_success") else 0,
                        1 if meta.get("synthesize", True) else 0,
                        float(meta.get("start_time") or time.time()),
                        meta.get("end_time"),
                        meta.get("duration_seconds"),
                    ),
                )
        except Exception:
            pass


def _is_job_worker_flock_held(task_id: str) -> bool:
    lock_path = _get_job_dir(task_id) / "worker.lock"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a+", encoding="utf-8") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                return True
            else:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                return False
    except Exception:
        return False


def _is_job_active(meta: dict) -> bool:
    status = meta.get("status")
    if status not in ("starting", "running"):
        return False
    task_id = meta.get("task_id") or meta.get("id") or ""
    if task_id and _is_job_worker_flock_held(task_id):
        return True
    child_pid = meta.get("child_pid")
    worker_pid = meta.get("worker_pid")
    if _is_pid_running(child_pid) or _is_pid_running(worker_pid):
        return True
    start_time = meta.get("start_time") or 0
    if status == "starting" and (time.time() - float(start_time)) < 5.0:
        return True
    return False


def _find_active_duplicate_job(command: str, cwd: str, db_path: Path | str = FORGE_DB_PATH) -> Optional[dict]:
    norm_cmd = command.strip()
    norm_cwd = cwd.strip()
    if TASKS_DIR.exists():
        for entry in sorted(TASKS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not entry.is_dir():
                continue
            meta = _read_job_meta(entry.name, db_path=db_path)
            if not meta:
                continue
            if meta.get("command", "").strip() == norm_cmd and meta.get("cwd", "/workspace").strip() == norm_cwd:
                if _is_job_active(meta):
                    return meta
    return None


def _check_recent_repeated_job_failures(
    command: str,
    name: str,
    db_path: Path | str = FORGE_DB_PATH,
    window_seconds: float = 600.0,
    max_failures: int = 2,
) -> tuple[bool, str]:
    """Circuit breaker: block spawning detached jobs if the same command or job name failed >= max_failures times in the last window_seconds."""
    now = time.time()
    cutoff = now - window_seconds
    norm_cmd = command.strip()
    norm_name = name.strip().lower()
    generic_names = {"", "ad-hoc background task", "background task", "job", "test"}

    script_match = re.search(r"\b(?:python[0-9.]*|bash|sh)\s+([^\s;\"'|&>]+\.(?:py|sh))\b", norm_cmd)
    target_script = script_match.group(1) if script_match else ""

    try:
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, name, command, exit_code, end_time
                FROM forge_jobs
                WHERE status IN ('failed', 'timed_out') AND start_time >= ?
                ORDER BY start_time DESC
                """,
                (cutoff,),
            ).fetchall()
    except Exception:
        return True, ""

    matching_failures = []
    for r in rows:
        r_cmd = str(r["command"] or "").strip()
        r_name = str(r["name"] or "").strip().lower()
        same_cmd = (r_cmd == norm_cmd)
        same_script = bool(target_script and target_script in r_cmd)
        same_name = bool(norm_name and norm_name not in generic_names and r_name == norm_name)
        if same_cmd or same_script or same_name:
            matching_failures.append(r)

    if len(matching_failures) >= max_failures:
        recent_ids = ", ".join(r["id"] for r in matching_failures[:3])
        return False, (
            f"FORGE Detached Job Failure Circuit Breaker Triggered: Job '{name or norm_cmd[:60]}' has already failed "
            f"{len(matching_failures)} times in the last {int(window_seconds // 60)} minutes ({recent_ids}). "
            "Do NOT repeatedly edit and re-fire 'forge.py job start' in a loop. "
            "Verify your fix locally with a targeted test, enqueue a structured ForgePlan via 'forge.py enqueue', "
            "or surface the concrete root-cause blocker to Ryan."
        )
    return True, ""


MAX_DETACHED_JOB_CMD_BYTES: int = 110_000

_PYTHON_NO_ARG_FLAGS = frozenset("uBOEsSivqdbP")
_PYTHON_TAKES_ARG_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "\n"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_MODAL_CMD_FALLBACK_RE = re.compile(r"(?:^|[\s;&|])(?:\S*\.venv/(?:bin/)?modal\b|modal\s+run\b)")


def _parse_dotenv_value(raw_val: str) -> str:
    """Parse a dotenv value, stripping matching surrounding quotes or unquoted inline comments."""
    val = raw_val.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        if quote == "'":
            end_idx = val.find("'", 1)
            if end_idx != -1:
                return val[1:end_idx]
            return val
        # Double-quoted value: scan for unescaped closing quote
        i = 1
        chars: list[str] = []
        while i < len(val):
            ch = val[i]
            if ch == "\\" and i + 1 < len(val) and val[i + 1] in ('"', "\\"):
                chars.append(val[i + 1])
                i += 2
                continue
            if ch == '"':
                return "".join(chars)
            chars.append(ch)
            i += 1
        return val
    # Unquoted value: strip inline `#` comment preceded by start-of-value or whitespace
    return re.sub(r"(?:^|\s+)#.*$", "", val).strip()


def _load_dotenv_defaults(
    env: dict[str, str],
    dotenv_paths: tuple[Path, ...] = (WORKSPACE_DIR / ".env",),
) -> dict[str, str]:
    """Load KEY=VALUE defaults from dotenv files into `env` without overwriting existing non-empty values."""
    for raw_path in dotenv_paths:
        path = Path(raw_path)
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export ") or line.startswith("export\t"):
                line = line[6:].strip()
            if "=" not in line:
                continue
            key, raw_val = line.split("=", 1)
            key = key.strip()
            if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                continue
            if env.get(key):
                continue
            env[key] = _parse_dotenv_value(raw_val)
    return env


def _script_imports_modal(source: str, filename: str) -> bool:
    """Return True if parsed Python AST imports `modal` (ignoring comments and strings)."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "modal" or alias.name.startswith("modal."):
                    return True
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "modal" or mod.startswith("modal."):
                return True
    return False


def _tokenize_shell_segments(command: str) -> list[list[str]] | None:
    """Tokenize a shell command into separator-delimited segments, returning None on shlex parse error."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in _SHELL_SEPARATORS:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def preflight_validate_detached_job(
    command: str,
    cwd: str | Path = "/workspace",
    env: dict[str, str] | None = None,
    dotenv_paths: tuple[Path, ...] | None = None,
    modal_config_path: Path | None = None,
) -> tuple[bool, str]:
    """Run fast deterministic pre-flight checks before spawning a detached background job."""
    if not isinstance(command, str) or not command.strip():
        return False, "Detached job pre-flight failed: command is empty or whitespace-only."

    cmd_bytes = len(command.encode("utf-8"))
    if cmd_bytes > MAX_DETACHED_JOB_CMD_BYTES:
        return False, (
            f"Detached job pre-flight failed: command size ({cmd_bytes:,} bytes) exceeds "
            f"{MAX_DETACHED_JOB_CMD_BYTES:,}-byte Linux MAX_ARG_STRLEN safety limit "
            "(risks 'Argument list too long'). Write the payload/logic to a script file on disk "
            "or pass input via file/stdin instead of an oversized inline shell command."
        )

    uses_modal = bool(_MODAL_CMD_FALLBACK_RE.search(command))
    effective_cwd = Path(cwd)
    segments = _tokenize_shell_segments(command)

    if segments is not None:
        for seg in segments:
            idx = 0
            # Skip leading KEY=VAL env assignments (and optional leading `env` wrapper)
            while idx < len(seg):
                tok = seg[idx]
                if tok == "env" and idx == 0:
                    idx += 1
                    continue
                if _ENV_ASSIGN_RE.match(tok):
                    idx += 1
                    continue
                break
            if idx >= len(seg):
                continue

            cmd_tok = seg[idx]
            rest = seg[idx + 1 :]

            # Track `cd <dir>` prefix for resolving subsequent relative script paths
            if cmd_tok == "cd" and rest:
                target_dir = rest[0]
                if not any(ch in target_dir for ch in ("$", "*", "?", "[", "]")):
                    expanded = Path(os.path.expanduser(target_dir))
                    effective_cwd = expanded if expanded.is_absolute() else (effective_cwd / expanded)
                continue

            base_cmd = os.path.basename(cmd_tok)
            if ".venv/modal" in cmd_tok or base_cmd == "modal":
                uses_modal = True
                continue

            if not _PYTHON_BIN_RE.match(base_cmd):
                continue

            # Scan Python interpreter flags to locate target `.py` script (skipping `-c` and `-m`)
            script_tok: str | None = None
            j = 0
            while j < len(rest):
                tok = rest[j]
                if tok == "-c" or tok.startswith("-c"):
                    break
                if tok == "-m":
                    if j + 1 < len(rest) and (rest[j + 1] == "modal" or rest[j + 1].startswith("modal.")):
                        uses_modal = True
                    break
                if tok.startswith("-m"):
                    mod_name = tok[2:]
                    if mod_name == "modal" or mod_name.startswith("modal."):
                        uses_modal = True
                    break
                if tok in _PYTHON_TAKES_ARG_FLAGS:
                    j += 2
                    continue
                if tok.startswith(("-W", "-X", "--check-hash-based-pycs=")):
                    j += 1
                    continue
                if tok == "-":
                    break
                if tok.startswith("-"):
                    # Known short flags like -u, -B, -O, -E, -s (or combined -uB), or unknown flags
                    j += 1
                    continue
                script_tok = tok
                break

            if not script_tok or not script_tok.endswith(".py"):
                continue
            if any(ch in script_tok for ch in ("$", "*", "?", "[", "]")):
                continue

            raw_script_path = Path(script_tok)
            script_path = raw_script_path if raw_script_path.is_absolute() else (effective_cwd / raw_script_path)
            if not script_path.is_file():
                return False, f"Detached job pre-flight failed: Python script not found: {script_path}"

            try:
                source = script_path.read_text(encoding="utf-8")
            except OSError as exc:
                return False, f"Detached job pre-flight failed: Unable to read Python script {script_path}: {exc}"

            try:
                compile(source, str(script_path), "exec")
            except SyntaxError as exc:
                lineno = exc.lineno if exc.lineno is not None else "?"
                return False, (
                    f"Detached job pre-flight failed: SyntaxError in {script_path} "
                    f"at line {lineno}: {exc.msg}"
                )

            if not uses_modal and _script_imports_modal(source, str(script_path)):
                uses_modal = True

    if uses_modal:
        check_env = dict(os.environ if env is None else env)
        effective_dotenv_paths = (WORKSPACE_DIR / ".env",) if dotenv_paths is None else dotenv_paths
        _load_dotenv_defaults(check_env, dotenv_paths=effective_dotenv_paths)

        if modal_config_path is not None:
            effective_modal_cfg = Path(modal_config_path)
        elif check_env.get("MODAL_CONFIG_PATH"):
            effective_modal_cfg = Path(check_env["MODAL_CONFIG_PATH"])
        else:
            effective_modal_cfg = Path.home() / ".modal.toml"

        has_tokens = bool(check_env.get("MODAL_TOKEN_ID", "").strip() and check_env.get("MODAL_TOKEN_SECRET", "").strip())
        if not has_tokens and not effective_modal_cfg.is_file():
            return False, (
                "Detached job pre-flight failed: Modal usage detected, but Modal credentials are missing. "
                "Set MODAL_TOKEN_ID and MODAL_TOKEN_SECRET (in environment or /workspace/.env) "
                f"or configure {effective_modal_cfg} before starting this job."
            )

    return True, ""


def start_job(
    command: str,
    channel: str = "",
    name: str = "",
    timeout: int = 3600,
    cwd: str = "/workspace",
    notify_on_success: bool = True,
    synthesize: bool = True,
    allow_duplicate: bool = False,
    db_path: Path | str = FORGE_DB_PATH,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
    skip_preflight: bool = False,
    created_by: Optional[str] = None,
) -> dict:
    """Spawn a detached background shell job backed by `forge_jobs` and return its metadata immediately."""
    try:
        if not skip_preflight:
            ok_preflight, preflight_reason = preflight_validate_detached_job(command, cwd=cwd)
            if not ok_preflight:
                raise ValueError(preflight_reason)
        channel = channel or get_default_origin_channel()
        TASKS_DIR.mkdir(parents=True, exist_ok=True)
        enqueue_lock_path = TASKS_DIR / ".enqueue.lock"

        with open(enqueue_lock_path, "a+", encoding="utf-8") as elock:
            fcntl.flock(elock.fileno(), fcntl.LOCK_EX)
            try:
                if not allow_duplicate:
                    existing = _find_active_duplicate_job(command, cwd, db_path=db_path)
                    if existing:
                        dup_meta = dict(existing)
                        dup_meta["deduplicated"] = True
                        return dup_meta

                    ok_cb, cb_reason = _check_recent_repeated_job_failures(command, name, db_path=db_path)
                    if not ok_cb:
                        raise RuntimeError(cb_reason)

                name_clean = _humanize_job_name(name) or "Ad-Hoc Background Task"
                slug = re.sub(r"[^a-zA-Z0-9_-]", "", name_clean.lower().replace(" ", "-"))[:20] or "job"
                task_id = f"dt-{int(time.time())}-{slug}"
                task_dir = _get_job_dir(task_id)
                if task_dir.exists():
                    task_id = f"dt-{int(time.time() * 1000)}-{slug}"
                    task_dir = _get_job_dir(task_id)
                task_dir.mkdir(parents=True, exist_ok=True)

                log_file = task_dir / "run.log"
                log_file.touch(exist_ok=True)

                is_prod = _is_prod_forge_env(db_path)
                offload_dispatched = bool(is_prod or _is_post_offload_turn_lock_active(batch_state_path))
                resolved_created_by = (
                    _normalize_spec_author(created_by)
                    or _normalize_spec_author(_get_current_agent_key())
                    or _resolve_job_author({"channel": channel})
                )
                meta = {
                    "task_id": task_id,
                    "name": name_clean,
                    "command": command,
                    "channel": channel,
                    "created_by": resolved_created_by,
                    "timeout": int(timeout),
                    "cwd": cwd,
                    "status": "starting",
                    "worker_pid": None,
                    "child_pid": None,
                    "start_time": time.time(),
                    "start_time_iso": datetime.now(timezone.utc).isoformat(),
                    "end_time": None,
                    "duration_seconds": None,
                    "exit_code": None,
                    "notify_on_success": bool(notify_on_success),
                    "synthesize": bool(synthesize),
                    "offload_dispatched": offload_dispatched,
                    "log_file": str(log_file),
                }
                _write_job_meta(task_id, meta, db_path=db_path)

                worker_cmd = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "_job_worker",
                    task_id,
                    "--db-path",
                    str(db_path),
                ]
                proc = subprocess.Popen(
                    worker_cmd,
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )

                time.sleep(0.15)
                updated_meta = _read_job_meta(task_id, db_path=db_path) or meta
                if not updated_meta.get("worker_pid"):
                    updated_meta["worker_pid"] = proc.pid
                    _write_job_meta(task_id, updated_meta, db_path=db_path)
                is_quiet_probe = not bool(notify_on_success) and not bool(synthesize)
                if not is_quiet_probe and not _is_vault_job(updated_meta):
                    if is_prod and JOB_WIDGET_MIN_DURATION_SECONDS <= 0.0:
                        post_or_update_job_widget(task_id, db_path=db_path)
                    sync_forge_channel_header(db_path=db_path)

                return updated_meta
            finally:
                fcntl.flock(elock.fileno(), fcntl.LOCK_UN)
    except BaseException:
        clear_offload_dispatched(batch_state_path)
        raise


def _run_job_worker(
    task_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
) -> None:
    """Internal entrypoint executed in the detached background job worker process."""
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta:
        sys.exit(1)

    task_dir = _get_job_dir(task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    lock_file_path = task_dir / "worker.lock"
    lock_fh = open(lock_file_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        lock_fh.close()
        return

    try:
        _run_job_worker_locked(task_id, meta, db_path=db_path, batch_state_path=batch_state_path)
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lock_fh.close()


JOB_WIDGET_MIN_DURATION_SECONDS: float = 0.0


def _run_job_worker_locked(
    task_id: str,
    meta: dict,
    db_path: Path | str = FORGE_DB_PATH,
    batch_state_path: Path | str = "/tmp/batch_guard_state.json",
) -> None:
    meta["worker_pid"] = os.getpid()
    meta["status"] = "running"
    _write_job_meta(task_id, meta, db_path=db_path)
    is_quiet_probe = not bool(meta.get("notify_on_success", True)) and not bool(meta.get("synthesize", True))
    if _is_prod_forge_env(db_path) and not is_quiet_probe:
        if JOB_WIDGET_MIN_DURATION_SECONDS <= 0.0:
            post_or_update_job_widget(task_id, db_path=db_path)
        sync_forge_channel_header(db_path=db_path)

    command = meta["command"]
    timeout = meta.get("timeout", 3600)
    cwd = meta.get("cwd", "/workspace")
    channel = meta.get("channel", "zero-chat")
    name = meta.get("name", "Background Task")
    log_file_path = Path(meta["log_file"])

    start_ts = time.time()
    exit_code = -1
    timed_out = False
    cancelled = False

    with open(log_file_path, "a", encoding="utf-8") as lf:
        lf.write(f"--- [Detached Runner] Started at {datetime.now(timezone.utc).isoformat()} ---\n")
        lf.write(f"--- Command: {command} ---\n")
        lf.write(f"--- Target Channel: {channel} | Timeout: {timeout}s ---\n\n")
        lf.flush()

        try:
            worker_env = os.environ.copy()
            _load_dotenv_defaults(worker_env)
            if "/workspace" not in worker_env.get("PYTHONPATH", ""):
                worker_env["PYTHONPATH"] = f"/workspace:{worker_env.get('PYTHONPATH', '')}".strip(":")
            child_proc = subprocess.Popen(
                command,
                shell=True,
                cwd=cwd,
                env=worker_env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                preexec_fn=_apply_low_priority if hasattr(os, "nice") else None,
            )
            meta["child_pid"] = child_proc.pid
            _write_job_meta(task_id, meta, db_path=db_path)

            try:
                while True:
                    elapsed = time.time() - start_ts
                    remaining = timeout - elapsed
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)
                    wait_slice = min(15.0, remaining)
                    try:
                        exit_code = child_proc.wait(timeout=wait_slice)
                        break
                    except subprocess.TimeoutExpired:
                        lf.flush()
                        fresh = _read_job_meta(task_id, db_path=db_path)
                        if fresh and fresh.get("status") == "cancelled":
                            cancelled = True
                            try:
                                if hasattr(os, "killpg") and child_proc.pid and child_proc.pid > 1:
                                    os.killpg(os.getpgid(child_proc.pid), signal.SIGTERM)
                                else:
                                    child_proc.terminate()
                            except Exception:
                                try:
                                    child_proc.terminate()
                                except Exception:
                                    pass
                            try:
                                child_proc.wait(timeout=1.0)
                            except subprocess.TimeoutExpired:
                                try:
                                    if hasattr(os, "killpg") and child_proc.pid and child_proc.pid > 1:
                                        os.killpg(os.getpgid(child_proc.pid), signal.SIGKILL)
                                    else:
                                        child_proc.kill()
                                except Exception:
                                    try:
                                        child_proc.kill()
                                    except Exception:
                                        pass
                                try:
                                    child_proc.wait(timeout=1.0)
                                except Exception:
                                    pass
                            exit_code = -15
                            break
                        fresh_status = str(fresh.get("status") or "").strip().lower() if fresh else ""
                        elapsed_now = time.time() - start_ts
                        if (
                            _is_prod_forge_env(db_path)
                            and not is_quiet_probe
                            and elapsed_now >= JOB_WIDGET_MIN_DURATION_SECONDS
                            and fresh_status not in TERMINAL_JOB_STATUSES
                        ):
                            post_or_update_job_widget(task_id, db_path=db_path)
            except subprocess.TimeoutExpired:
                timed_out = True
                lf.write(f"\n--- [Detached Runner] ERROR: Task exceeded {timeout}s timeout. Terminating... ---\n")
                lf.flush()
                try:
                    os.killpg(os.getpgid(child_proc.pid), signal.SIGTERM)
                    time.sleep(1.0)
                    if child_proc.poll() is None:
                        os.killpg(os.getpgid(child_proc.pid), signal.SIGKILL)
                except Exception:
                    pass
                exit_code = -99
        except Exception as ex:
            lf.write(f"\n--- [Detached Runner] Process spawn error: {ex} ---\n")
            lf.flush()
            exit_code = -1

    end_ts = time.time()
    duration = end_ts - start_ts

    fresh_meta = _read_job_meta(task_id, db_path=db_path) or meta
    if fresh_meta.get("status") == "cancelled":
        cancelled = True

    final_status = "cancelled" if cancelled else ("timed_out" if timed_out else ("completed" if exit_code == 0 else "failed"))
    fresh_meta["status"] = final_status
    fresh_meta["exit_code"] = exit_code
    fresh_meta["end_time"] = end_ts
    fresh_meta["duration_seconds"] = duration
    _write_job_meta(task_id, fresh_meta, db_path=db_path)
    if _is_prod_forge_env(db_path):
        should_post_terminal_card = bool(
            fresh_meta.get("forge_message_id")
            or (not is_quiet_probe and duration >= JOB_WIDGET_MIN_DURATION_SECONDS)
        )
        if should_post_terminal_card:
            post_or_update_job_widget(task_id, db_path=db_path)
        if final_status == "completed":
            prune_completed_job_widgets(db_path=db_path)
    sync_forge_channel_header(db_path=db_path)

    # Check if log_file_path has zero non-header lines due to stdout/stderr file redirection in command
    try:
        if log_file_path.exists():
            log_content = log_file_path.read_text(encoding="utf-8", errors="replace")
            non_header_lines = [
                line for line in log_content.splitlines()
                if line.strip() and not (
                    line.strip().startswith("--- [Detached Runner]")
                    or line.strip().startswith("--- Command:")
                    or line.strip().startswith("--- Target Channel:")
                )
            ]
            if not non_header_lines:
                redir_target = None
                for m in re.finditer(r'(?:^|\s)[12]?>>?\s*([^\s;&|>]+)', command):
                    cand = m.group(1).strip().strip("'\"")
                    if cand not in ("/dev/null", "&1", "&2"):
                        redir_target = cand
                        break
                if redir_target:
                    redir_path = Path(redir_target)
                    if not redir_path.is_absolute():
                        redir_path = Path(cwd) / redir_path
                    if redir_path.exists() and redir_path.is_file():
                        redir_lines = redir_path.read_text(encoding="utf-8", errors="replace").splitlines()
                        tail_lines = redir_lines[-40:]
                        if tail_lines:
                            with open(log_file_path, "a", encoding="utf-8") as lf:
                                lf.write("\n".join(tail_lines) + "\n")
    except Exception:
        pass

    dur_str = _format_duration(duration)
    notify_on_success = fresh_meta.get("notify_on_success", False)
    if not notify_on_success:
        try:
            from tools.bridge_state import get_runtime_rules
            notify_on_success = get_runtime_rules().get("detached_notify_on_success", False)
        except Exception:
            pass

    if final_status == "completed" and not notify_on_success:
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n[Detached Runner] Task completed successfully in {dur_str}. Suppressing success notification (failure-only policy active).\n")
        return

    turn_lock_active = bool(fresh_meta.get("offload_dispatched")) or _is_post_offload_turn_lock_active(batch_state_path)
    is_prod_env = _is_prod_forge_env(db_path)
    is_custom_in_flight = (DATA_DIR / "in_flight_turn.json").resolve() != (WORKSPACE_DIR / "data" / "in_flight_turn.json").resolve()
    is_in_flight_mocked = getattr(_is_channel_turn_actively_in_flight, "__module__", "") != __name__ or hasattr(_is_channel_turn_actively_in_flight, "_mock_name")
    check_in_flight = is_prod_env or is_custom_in_flight or is_in_flight_mocked

    if turn_lock_active and is_prod_env and _is_channel_turn_actively_in_flight(channel):
        wait_deadline = time.time() + 15.0
        while time.time() < wait_deadline and _is_channel_turn_actively_in_flight(channel):
            time.sleep(0.5)

    # Suppress redundant outbox synthesis alerts ONLY when a short (<25s) task COMPLETED successfully
    # while the originating channel's interactive turn is still actively in-flight and polling it directly,
    # and notify_on_success was not explicitly requested.
    # NEVER suppress failed or timed_out task wakeups, and NEVER suppress when the active turn was locked
    # by FORGE Post-Offload Turn Lock (since the agent cannot execute inline and requires a completion wakeup turn).
    channel_in_flight = _is_channel_turn_actively_in_flight(channel) if check_in_flight else False
    if final_status == "completed" and duration < 25.0 and channel_in_flight and not turn_lock_active and not notify_on_success:
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(
                f"\n[Detached Runner] Short task ({dur_str}, status={final_status}) finished while "
                f"origin channel ({channel}) turn is still actively in-flight. "
                "Suppressing duplicate outbox notification so active turn handles result inline.\n"
            )
        return

    synthesize = fresh_meta.get("synthesize", True)
    is_quiet_probe = not notify_on_success and not synthesize
    # When --no-synthesize is explicitly passed and the originating channel's
    # interactive turn is still actively in-flight, suppress raw outbox failure dumps so
    # the active turn can inspect and recover inline without spamming Discord.
    if not synthesize and channel_in_flight and not turn_lock_active:
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(
                f"\n[Detached Runner] --no-synthesize probe ({dur_str}, status={final_status}) finished while "
                f"origin channel ({channel}) turn is still actively in-flight. "
                "Suppressing raw outbox notification so active turn handles result inline.\n"
            )
        return

    # Internal diagnostic probes launched with --silent-on-success --no-synthesize must never post
    # raw failure banners to Discord even if the originating channel turn has already finished.
    if is_quiet_probe:
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(
                f"\n[Detached Runner] Quiet probe ({dur_str}, status={final_status}) finished while "
                f"origin channel ({channel}) turn is not in-flight. "
                "Suppressing raw outbox failure banner to prevent false-alarm Discord spam.\n"
            )
        return

    persona_name = "Ivy" if str(channel).strip().lstrip("#") in ("baseball", str(BASEBALL_CHANNEL_ID)) else "Zero"
    if synthesize and final_status in ("completed", "failed", "timed_out"):
        status_banner = (
            "DETACHED TASK COMPLETE"
            if final_status == "completed"
            else ("DETACHED TASK TIMED OUT" if final_status == "timed_out" else "DETACHED TASK FAILED")
        )
        directive_text = (
            f"The background task has finished successfully. Review the execution log at {log_file_path}, "
            f"extract the key results, metrics, or anomalies, and deliver a concise, natural executive briefing directly to Ryan in character as {persona_name}."
            if final_status == "completed"
            else (
                f"The background task exited with status '{final_status}' (exit code {exit_code}). "
                f"Inspect the execution log at {log_file_path}, diagnose the failure, fix the underlying bug or script issue if appropriate, "
                f"and either relaunch or report the root cause concisely to Ryan in character as {persona_name}. "
                f"If this task failure was already handled inline during your previous turn, emit [NO_REPLY]."
            )
        )
        synthesis_prompt = f"""[SYSTEM NOTIFICATION: {status_banner}]
Task Name: {name} (ID: {task_id})
Duration: {dur_str} | Exit Code: {exit_code}
Log Path: {log_file_path}

Directive:
{directive_text}
"""
        try:
            from tools.outbox import queue_agent_turn
            queue_agent_turn(
                channel=channel,
                prompt=synthesis_prompt,
                job_name=f"Detached Task: {name}",
            )
            with open(log_file_path, "a", encoding="utf-8") as lf:
                lf.write(f"\n[Detached Runner] 🟢 Dispatched autonomous agent synthesis turn ({final_status}) via Outbox.\n")
            return
        except Exception as se:
            with open(log_file_path, "a", encoding="utf-8") as lf:
                lf.write(f"\n[Detached Runner] Warning: Agent synthesis queue failed ({se}). Falling back to direct outbox message.\n")

    log_snippet = ""
    try:
        with open(log_file_path, "r", encoding="utf-8", errors="replace") as lf:
            lines = lf.readlines()
            filtered = [
                line.rstrip() for line in lines
                if line.strip() and not line.strip().startswith("--- [Detached Runner]")
            ]
            tail = filtered[-12:]
            if tail:
                log_snippet = "\n```text\n" + "\n".join(tail) + "\n```"
    except Exception:
        pass

    if final_status == "completed":
        header = f"✅ **Background Task Complete: {name}** ({dur_str})"
    elif final_status == "timed_out":
        header = f"⏱️ **Background Task Timed Out: {name}** (Limit: {timeout}s)"
    elif final_status == "cancelled":
        header = f"🛑 **Background Task Cancelled: {name}** (after {dur_str})"
    else:
        header = f"❌ **Background Task Failed: {name}** (Exit Code: {exit_code}, after {dur_str})"

    msg_lines = [header]
    if log_snippet:
        snippet_header = "**Output:**" if final_status == "completed" else "**Error Excerpt:**"
        msg_lines.append(f"{snippet_header}{log_snippet}")

    msg_lines.append(f"• *Inspect full logs:* `python3 /workspace/tools/detached_runner.py logs {task_id}`")
    outbox_body = "\n".join(msg_lines)

    try:
        from tools.outbox import queue_outbox_message
        queue_outbox_message(
            channel=channel,
            content=outbox_body,
            source_turn=f"detached-{task_id}",
        )
    except Exception as oe:
        with open(log_file_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n[Detached Runner] Failed to dispatch outbox message: {oe}\n")


def cancel_job(task_id: str, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Cancel an active background job and immediately prune its #forge embed card."""
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta:
        return {"error": f"Task '{task_id}' not found."}

    child_pid = meta.get("child_pid")
    worker_pid = meta.get("worker_pid")

    meta["status"] = "cancelled"
    meta["end_time"] = meta.get("end_time") or time.time()
    _write_job_meta(task_id, meta, db_path=db_path)

    killed = False
    own_pgid = os.getpgrp() if hasattr(os, "getpgrp") else None
    for pid in (child_pid, worker_pid):
        if pid and _is_pid_running(pid):
            pid_i = int(pid)
            pgid = None
            try:
                if hasattr(os, "getpgid"):
                    cand_pgid = os.getpgid(pid_i)
                    if cand_pgid and cand_pgid != own_pgid:
                        pgid = cand_pgid
            except Exception:
                pgid = None
            try:
                if pgid is not None and hasattr(os, "killpg"):
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    os.kill(pid_i, signal.SIGTERM)
                killed = True
            except Exception:
                try:
                    os.kill(pid_i, signal.SIGTERM)
                    killed = True
                except Exception:
                    pass
            deadline = time.time() + 1.0
            while time.time() < deadline and _is_pid_running(pid_i):
                time.sleep(0.05)
            if _is_pid_running(pid_i):
                try:
                    if pgid is not None and hasattr(os, "killpg"):
                        os.killpg(pgid, signal.SIGKILL)
                    else:
                        os.kill(pid_i, signal.SIGKILL)
                except Exception:
                    try:
                        os.kill(pid_i, signal.SIGKILL)
                    except Exception:
                        pass

    if _is_prod_forge_env(db_path):
        prune_completed_job_widgets(db_path=db_path)
        sync_forge_channel_header(db_path=db_path)

    return {"task_id": task_id, "status": "cancelled", "process_killed": killed}


def get_job_status(task_id: str, db_path: Path | str = FORGE_DB_PATH) -> dict:
    """Get status of a specific detached job."""
    meta = _read_job_meta(task_id, db_path=db_path)
    if not meta:
        return {"error": f"Task '{task_id}' not found."}

    child_pid = meta.get("child_pid")
    worker_pid = meta.get("worker_pid")
    is_alive = _is_pid_running(child_pid) or _is_pid_running(worker_pid)

    if meta["status"] == "running" and not is_alive:
        meta["status"] = "unknown_exit"

    meta["is_running"] = is_alive
    if is_alive:
        meta["current_duration"] = _format_duration(time.time() - float(meta["start_time"]))
    elif meta.get("duration_seconds"):
        meta["current_duration"] = _format_duration(float(meta["duration_seconds"]))

    return meta


def list_jobs(limit: int = 15, db_path: Path | str = FORGE_DB_PATH) -> list[dict]:
    """List recent detached jobs from SQLite (or TASKS_DIR fallback)."""
    tasks: list[dict] = []
    seen: set[str] = set()
    try:
        rows = _query_unified_rows(
            "SELECT * FROM forge_jobs",
            db_path=db_path,
            sort_key="start_time",
            reverse=True,
            limit=limit,
        )
        for d in rows:
            d["task_id"] = d["id"]
            d["is_running"] = _is_pid_running(d.get("child_pid")) or _is_pid_running(d.get("worker_pid"))
            tasks.append(d)
            seen.add(d["id"])
    except Exception:
        pass

    if len(tasks) < limit and TASKS_DIR.exists():
        for entry in sorted(TASKS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if entry.is_dir() and entry.name not in seen:
                meta = _read_job_meta(entry.name, db_path=db_path)
                if meta:
                    meta["is_running"] = _is_pid_running(meta.get("child_pid"))
                    tasks.append(meta)
                    if len(tasks) >= limit:
                        break
    return tasks


# ---------------------------------------------------------------------------
# 5. Pillar 4: Deterministic Decisions Framework (Inline Approval Cards)
# ---------------------------------------------------------------------------

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(\d+(\.\d+)*)?$")
_TRIVIAL_SHELL_CMDS = frozenset({"cd", "export", "true", ":", "echo", "sleep"})
_PYTHON_VALUE_FLAGS = frozenset({"-W", "-X", "--check-hash-based-pycs"})


def _classify_shell_segment(segment: list[str]) -> str:
    """Classify a single parsed shell command segment as 'outbox', 'trivial', or 'real'."""
    idx = 0
    while idx < len(segment) and segment[idx] in ("(", "{", "!"):
        idx += 1
    rem = segment[idx:]
    while rem and rem[-1] in (")", "}"):
        rem = rem[:-1]

    # Strip leading VAR=val assignments and `env` / `command` / `time` wrappers
    while rem:
        head_tok = rem[0]
        if _ENV_ASSIGN_RE.match(head_tok):
            rem = rem[1:]
            continue
        head_base = Path(head_tok).name
        if head_base == "env":
            rem = rem[1:]
            while rem and (rem[0].startswith("-") or _ENV_ASSIGN_RE.match(rem[0])):
                rem = rem[1:]
            continue
        if head_base in ("command", "time", "nohup"):
            rem = rem[1:]
            continue
        break

    if not rem:
        return "trivial"

    head_base = Path(rem[0]).name
    if head_base in _TRIVIAL_SHELL_CMDS:
        return "trivial"

    if head_base == "outbox.py":
        return "outbox"

    if _PYTHON_BIN_RE.match(head_base):
        p_idx = 1
        while p_idx < len(rem):
            tok = rem[p_idx]
            if tok == "-m":
                if p_idx + 1 < len(rem) and rem[p_idx + 1] in ("tools.outbox", "outbox"):
                    return "outbox"
                return "real"
            if tok == "-c":
                return "real"
            if tok in _PYTHON_VALUE_FLAGS:
                p_idx += 2
                continue
            if tok.startswith("-"):
                p_idx += 1
                continue
            return "outbox" if Path(tok).name == "outbox.py" else "real"
        return "real"

    if head_base in ("bash", "sh", "zsh"):
        for s_idx in range(1, len(rem)):
            if rem[s_idx] == "-c" and s_idx + 1 < len(rem):
                has_outbox, has_real = _analyze_shell_outbox_only(rem[s_idx + 1])
                if has_outbox and not has_real:
                    return "outbox"
                return "real"

    return "real"


def _analyze_shell_outbox_only(cmd: str) -> tuple[bool, bool]:
    """Return (has_outbox, has_real) across quote-aware shell chain segments."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    tokens = list(lex)

    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok and all(ch in ";&|\n" for ch in tok):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)

    has_outbox = False
    has_real = False
    for seg in segments:
        kind = _classify_shell_segment(seg)
        if kind == "outbox":
            has_outbox = True
        elif kind == "real":
            has_real = True
    return has_outbox, has_real


def _validate_decision_shell_payload(handler_type: str, payload: dict) -> tuple[bool, str]:
    """Pre-flight validate `shell` Decision Card payloads so malformed bash/python quoting fails at stage time rather than on Approve click."""
    handler_norm = (handler_type or "").strip().lower()
    if handler_norm not in ("shell", "shell_cmd", "cmd", "bash"):
        return True, ""
    if not isinstance(payload, dict):
        return False, "Decision Card with handler 'shell' requires a dict payload."
    raw_cmd = payload.get("command")
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return False, "Decision Card with handler 'shell' requires a non-empty 'command' in payload."
    cmd = raw_cmd.strip()

    # 1. Bash syntax pre-flight (`bash -n`)
    try:
        chk = subprocess.run(["bash", "-n", "-c", cmd], capture_output=True, text=True, timeout=5)
        if chk.returncode != 0:
            err_msg = (chk.stderr or chk.stdout or "syntax error").strip().splitlines()[0]
            return False, (
                f"Decision Card shell command has invalid bash syntax ({err_msg}). "
                "Write multi-line Python/shell logic to a standalone script in /workspace/scratch/<name>.py and stage 'python3 /workspace/scratch/<name>.py' instead."
            )
    except Exception:
        pass

    # 2. If `python3 -c` is used inline, block multi-line inline scripts or verify AST syntax via shlex
    if re.search(r"\bpython[0-9.]*\s+-c\b", cmd):
        if "\n" in cmd or '"""' in cmd or "'''" in cmd:
            return False, (
                "Decision Card 'shell' payload contains a multi-line or triple-quoted inline 'python3 -c' string, "
                "which breaks under '/bin/sh -c' quoting when clicked. Write the script to '/workspace/scratch/<name>.py' "
                "and stage 'python3 /workspace/scratch/<name>.py' as the command."
            )
        try:
            tokens = shlex.split(cmd)
            for idx, tok in enumerate(tokens):
                if tok == "-c" and idx + 1 < len(tokens) and idx > 0 and "python" in tokens[idx - 1]:
                    ast.parse(tokens[idx + 1])
        except SyntaxError as e:
            return False, (
                f"Decision Card inline 'python3 -c' payload has a Python SyntaxError ({e.msg} at line {e.lineno}). "
                "Write the script to '/workspace/scratch/<name>.py' and stage 'python3 /workspace/scratch/<name>.py' instead."
            )
        except ValueError as e:
            return False, f"Decision Card shell command has unbalanced quotes ({e})."

    # 3. Reject inert Decision Cards whose only real action is invoking outbox.py
    try:
        has_outbox, has_real = _analyze_shell_outbox_only(cmd)
    except ValueError as e:
        return False, f"Decision Card shell command has unbalanced quotes ({e})."
    if has_outbox and not has_real:
        return False, (
            "Decision Card 'shell' payload only invokes outbox.py rather than a real action. "
            "Use handler_type='forge_enqueue' or stage a real executable script/command instead."
        )

    return True, ""


def _ensure_decision_action_clarity(
    summary: str,
    handler_type: str,
    payload: Optional[dict] = None,
    card_title: str = "",
) -> str:
    """Ensure that every pending Decision Card explicitly states an '**Approve Action:**' line.

    If the summary already contains an explicit '**Approve Action:**' line, it is returned as-is.
    Otherwise, an explicit '**Approve Action:**' line is deterministically derived from the handler and payload.
    """
    clean_summary = (summary or "").strip()
    if re.search(r"\*\*Approve Action:\*\*", clean_summary, re.IGNORECASE):
        return clean_summary

    handler = (handler_type or "").strip().lower()
    p = payload if isinstance(payload, dict) else {}

    action_text = ""
    if handler == "docker_compose":
        service = p.get("service") or "service"
        act = p.get("action") or "up -d"
        action_text = f"Execute `docker compose {act} {service}`"
    elif handler in ("shell", "shell_cmd", "cmd", "bash"):
        cmd = str(p.get("command") or "").strip()
        if p.get("action"):
            action_text = str(p["action"]).strip()
        elif cmd:
            action_text = f"Run `{cmd}`"
        else:
            action_text = "Execute shell command"
    elif handler == "send_mail":
        to_addr = p.get("to") or "recipient"
        subj = p.get("subject") or ""
        subj_str = f" (Subject: {subj})" if subj else ""
        action_text = f"Send email to `{to_addr}`{subj_str}"
    elif handler == "gh_merge":
        pr_num = p.get("pr_number") or ""
        action_text = f"Merge PR #{pr_num}" if pr_num else "Merge pull request"
    elif handler == "bridge_reload":
        target_agent = _resolve_reload_decision_agent({"payload": p})
        if target_agent == "all":
            action_text = "Trigger idle-gated in-place reload for Zero, Vulcan, and Ivy"
        elif target_agent == "vulcan":
            action_text = "Trigger Vulcan in-place bridge reload"
        elif target_agent == "ivy":
            if _is_restart_container_payload(p):
                action_text = "Restart Ivy Discord bridge via Host 2 Docker Compose"
            else:
                action_text = "Trigger Ivy in-place bridge reload"
        else:
            action_text = "Trigger Zero in-place bridge reload"
    elif handler == "file_delete":
        paths = p.get("paths") or p.get("files") or ([p["path"]] if p.get("path") else [])
        if paths:
            action_text = f"Delete {', '.join(str(path_item) for path_item in paths[:3])}"
        elif p.get("command"):
            action_text = f"Delete via `{p['command']}`"
        else:
            action_text = "Delete target files"
    elif handler == "forge_enqueue":
        p_title = str(p.get("title") or "").strip()
        c_title = str(card_title or "").strip()
        p_norm = p_title.rstrip(".").strip().casefold()
        c_norm = c_title.rstrip(".").strip().casefold()
        is_redundant = bool(c_norm) and (not p_norm or p_norm in c_norm or c_norm in p_norm)
        if is_redundant:
            cnt = p.get("chunk_count")
            if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt > 0:
                action_text = f"Queue this {cnt}-chunk build in #forge"
            else:
                action_text = "Queue this build in #forge"
        else:
            title = p_title or p.get("plan_file") or "build"
            action_text = f"Enqueue FORGE build `{title}`"
    elif handler == "brief_proposal":
        cal_action = str(p.get("action") or "").strip()
        cal_args = p.get("args") if isinstance(p.get("args"), dict) else {}
        cal_summary = str(cal_args.get("summary") or "").strip()
        cal_event_id = str(cal_args.get("event_id") or "").strip()
        if cal_action == "calendar.create":
            label = cal_summary or "New Event"
            action_text = f"Create Google Calendar event `{label}` via BRIEF Approval Gate"
        elif cal_action == "calendar.update":
            label = cal_summary or cal_event_id or "event"
            action_text = f"Update Google Calendar event `{label}` via BRIEF Approval Gate"
        else:
            proposal_ref = str(p.get("proposal_id") or cal_action or "calendar").strip()
            action_text = f"Execute BRIEF proposal `{proposal_ref}` via BRIEF Approval Gate"
    elif handler == "wake":
        action_text = str(p.get("action") or "").strip() or "Trigger follow-up agent continuation"
    elif handler in ("noop", "approval"):
        action_text = str(p.get("action") or p.get("receipt") or p.get("note") or "Approve requested action")
    elif p.get("action"):
        action_text = str(p["action"]).strip()
    elif handler:
        action_text = f"Execute {handler_type}"
    else:
        action_text = "Confirm requested action"

    if not clean_summary:
        return f"**Approve Action:** {action_text}"
    return f"{clean_summary}\n\n**Approve Action:** {action_text}"


def _resolve_decision_channel(channel_id: int) -> tuple[int, Optional[int]]:
    """Check if channel_id is a non-home / Crab Cavern channel and resolve destination channel.

    If channel_id is not a Home Turf channel (e.g. in CRAB_CAVERN_CHANNEL_IDS or
    not is_home_channel(int(channel_id))), redirects to ZERO_CHAT_CHANNEL_ID and
    returns (ZERO_CHAT_CHANNEL_ID, orig_channel_id).
    Otherwise returns (int(channel_id), None).
    """
    try:
        cid = int(channel_id)
    except (ValueError, TypeError):
        return ZERO_CHAT_CHANNEL_ID, None

    BRIEF_CHANNEL_ID = 1574655816236269569
    home_turf_ids: set[int] = {
        ZERO_CHAT_CHANNEL_ID,
        ZERO_OPS_CHANNEL_ID,
        FORGE_CHANNEL_ID,
        BASEBALL_CHANNEL_ID,
        BRIEF_CHANNEL_ID,
    }
    try:
        from tools.bridge_state import (
            CRAB_CAVERN_CHANNEL_IDS,
            DEFAULT_HOME_CHANNELS,
            get_runtime_rules,
            is_home_channel,
        )
        home_turf_ids.update(int(x) for x in DEFAULT_HOME_CHANNELS)
        home_turf_ids.update(int(x) for x in get_runtime_rules().get("home_channel_ids", []))
    except ImportError:
        try:
            from bridge_state import (
                CRAB_CAVERN_CHANNEL_IDS,
                DEFAULT_HOME_CHANNELS,
                get_runtime_rules,
                is_home_channel,
            )
            home_turf_ids.update(int(x) for x in DEFAULT_HOME_CHANNELS)
            home_turf_ids.update(int(x) for x in get_runtime_rules().get("home_channel_ids", []))
        except ImportError:
            CRAB_CAVERN_CHANNEL_IDS = set()

            def is_home_channel(ch):
                return int(ch) in home_turf_ids

    if cid in CRAB_CAVERN_CHANNEL_IDS:
        return ZERO_CHAT_CHANNEL_ID, cid

    if cid in home_turf_ids or is_home_channel(cid):
        return cid, None

    return ZERO_CHAT_CHANNEL_ID, cid


DEFAULT_DECISION_TTL_SECONDS = 259200.0  # 72 hours
_NON_EDITABLE_DECISION_HANDLERS = frozenset({"bridge_reload", "forge_enqueue"})


def _parse_brief_event_timestamp(raw_val: Any) -> Optional[float]:
    """Parse an ISO-8601 string, YYYY-MM-DD date, or numeric epoch into a UTC Unix timestamp."""
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        return float(raw_val)
    if not isinstance(raw_val, str):
        return None
    text = raw_val.strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        try:
            return float(text)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=PT_TZ).timestamp()
        except ValueError:
            return None
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PT_TZ)
        return dt.timestamp()
    except ValueError:
        return None


def _extract_brief_proposal_event_start_ts(payload: Any) -> Optional[float]:
    """Return the parsed event start Unix timestamp for a brief_proposal payload, if present."""
    payload_dict: dict[str, Any] = {}
    if isinstance(payload, str) and payload.strip():
        try:
            parsed = json.loads(payload)
            if isinstance(parsed, dict):
                payload_dict = parsed
        except Exception:
            return None
    elif isinstance(payload, dict):
        payload_dict = payload
    else:
        return None

    args = payload_dict.get("args") if isinstance(payload_dict.get("args"), dict) else {}
    for cand in (
        args.get("start"),
        args.get("start_time"),
        args.get("event_start"),
        payload_dict.get("event_start"),
        payload_dict.get("start_time"),
        payload_dict.get("start"),
    ):
        ts = _parse_brief_event_timestamp(cand)
        if ts is not None:
            return ts
    return None


def _resolve_decision_approve_label(
    handler_type: str,
    payload: Mapping[str, Any] | None = None,
) -> str:
    """Resolve an action-specific primary Approve button label (max 80 chars)."""
    handler_norm = str(handler_type or "").strip().lower()
    if handler_norm != "brief_proposal":
        return "Approve"

    payload_dict = dict(payload) if isinstance(payload, Mapping) else {}
    action = str(payload_dict.get("action") or "").strip().lower()

    if action == "gmail.archive_threads":
        args = _resolve_brief_modal_args(payload_dict)
        thread_ids = args.get("thread_ids")
        if not isinstance(thread_ids, (list, tuple, set)) or len(thread_ids) == 0:
            thread_ids = payload_dict.get("thread_ids")
        if isinstance(thread_ids, (list, tuple, set)) and len(thread_ids) > 0:
            count = len(thread_ids)
            label = "Archive 1 Thread" if count == 1 else f"Archive {count} Threads"
        else:
            label = "Archive Threads"
    elif action == "gmail.archive_thread":
        label = "Archive Thread"
    elif action == "gmail.create_draft":
        label = "Save Draft"
    elif action == "calendar.create":
        label = "Add to Calendar"
    elif action == "calendar.update":
        label = "Update Event"
    else:
        label = "Approve"

    return label[:80]


def _build_decision_card_components(
    decision_id: str,
    handler_type: str = "",
    *,
    disabled: bool = False,
    approve_label: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Build Discord action-row button components for a Decision Card, omitting Edit on non-editable handlers."""
    handler_norm = str(handler_type or "").strip().lower()
    primary_label = (str(approve_label).strip() if approve_label is not None else "") or "Approve"
    buttons: list[dict[str, Any]] = [
        {"type": 2, "style": 3, "label": primary_label[:80], "custom_id": f"forge_approve:{decision_id}"},
    ]
    if handler_norm not in _NON_EDITABLE_DECISION_HANDLERS:
        buttons.append(
            {"type": 2, "style": 2, "label": "Edit", "custom_id": f"forge_edit:{decision_id}"}
        )
    buttons.append(
        {"type": 2, "style": 4, "label": "Dismiss", "custom_id": f"forge_dismiss:{decision_id}"}
    )
    if disabled:
        for btn in buttons:
            btn["disabled"] = True
    return [{"type": 1, "components": buttons}]


def stage_decision(
    category: str,
    title: str,
    summary: str,
    handler_type: str,
    payload: dict,
    channel_id: int = ZERO_CHAT_CHANNEL_ID,
    ttl_seconds: float = DEFAULT_DECISION_TTL_SECONDS,
    is_private: Optional[bool] = None,
    db_path: Path | str = FORGE_DB_PATH,
    post_to_discord: bool = False,
    token: Optional[str] = None,
    wake_prompt: Optional[str] = None,
) -> dict:
    """Stage a deterministic Decision Card in SQLite (and optionally post directly to Discord)."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Decision Card 'title' must be a non-empty string.")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("Decision Card 'summary' must be a non-empty string.")

    handler_norm = (handler_type or "").strip().lower()
    if not handler_norm:
        raise ValueError("Decision Card 'handler_type' must be a non-empty string.")
    if handler_norm in ("noop", "approval"):
        raise ValueError(
            "No-op Decision Cards ('noop', 'approval') are prohibited: every Decision Card must wire a real executable handler."
        )
    if wake_prompt is not None and not isinstance(wake_prompt, str):
        raise ValueError("Decision Card 'wake_prompt' must be a string.")
    clean_wake = wake_prompt.strip() if wake_prompt is not None else ""
    if len(clean_wake) > 4000:
        raise ValueError("Decision Card 'wake_prompt' must be at most 4000 characters.")
    if handler_norm == "wake" and not clean_wake:
        raise ValueError("Decision Card with handler_type='wake' requires a non-empty 'wake_prompt'.")
    if not isinstance(payload, dict):
        raise ValueError("Decision Card 'payload' must be a dictionary.")

    ok_val, val_err = _validate_decision_shell_payload(handler_norm, payload)
    if not ok_val:
        raise ValueError(val_err)
    summary = _ensure_decision_action_clarity(summary, handler_norm, payload, card_title=title)
    now = time.time()
    expires_at = now + float(ttl_seconds)
    if handler_norm == "brief_proposal":
        event_start_ts = _extract_brief_proposal_event_start_ts(payload)
        if event_start_ts is not None:
            expires_at = min(expires_at, event_start_ts)
    slug = re.sub(r"[^a-z0-9]+", "", category.lower())[:8] or "act"
    decision_id = f"dec-{secrets.token_hex(6)}-{slug}"

    target_channel_id, orig_ch = _resolve_decision_channel(channel_id)
    if orig_ch is not None:
        channel_id = target_channel_id
        priv_flag = 1
        orig_tag = f"<#{orig_ch}>"
        if orig_tag not in summary:
            summary = f"📍 **Origin:** {orig_tag}\n{summary}"
    else:
        channel_id = target_channel_id
        priv_flag = 1 if (is_private if is_private is not None else (int(channel_id) == ZERO_CHAT_CHANNEL_ID)) else 0

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json,
                wake_prompt, channel_id, is_private, status, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                decision_id,
                category.strip(),
                title.strip(),
                summary.strip(),
                handler_type.strip(),
                json.dumps(payload),
                clean_wake,
                int(channel_id),
                priv_flag,
                expires_at,
                now,
            ),
        )

    msg_id = None
    if post_to_discord:
        if token is not None:
            msg_id = _post_decision_card_rest(decision_id, db_path=db_path, token=token)
        else:
            msg_id = _post_decision_card_rest(decision_id, db_path=db_path)

    redirected = orig_ch is not None
    return {
        "ok": True,
        "decision_id": decision_id,
        "channel_id": int(channel_id),
        "origin_channel_id": int(orig_ch) if redirected else None,
        "redirected_to_zero_chat": bool(redirected),
        "routing_note": (
            "Decision Card routed to #zero-chat (never say Click below in origin channel)"
            if redirected
            else None
        ),
        "discord_message_id": msg_id,
        "expires_at": expires_at,
    }


def stage_decision_card(
    category: str,
    title: str,
    summary: str,
    handler_type: str,
    payload: dict,
    channel_id: int = ZERO_CHAT_CHANNEL_ID,
    ttl_seconds: float = DEFAULT_DECISION_TTL_SECONDS,
    is_private: Optional[bool] = None,
    db_path: Path | str = FORGE_DB_PATH,
    post_to_discord: bool = False,
    wake_prompt: Optional[str] = None,
) -> dict:
    """Alias for `stage_decision`: stages a deterministic Decision Card without clipping multi-item summaries."""
    token = None
    if post_to_discord:
        token = _get_discord_token(
            for_forge_channel=(int(channel_id) == FORGE_CHANNEL_ID),
            for_channel_id=int(channel_id),
        )
    return stage_decision(
        category=category,
        title=title,
        summary=summary,
        handler_type=handler_type,
        payload=payload,
        channel_id=channel_id,
        ttl_seconds=ttl_seconds,
        is_private=is_private,
        db_path=db_path,
        post_to_discord=post_to_discord,
        token=token,
        wake_prompt=wake_prompt,
    )


def render_decision_card_embed(decision: sqlite3.Row | dict) -> dict:
    """Render a staged Decision Card as a native Discord Embed dictionary."""
    status = (decision.get("status") if isinstance(decision, dict) else decision["status"]) or "pending"
    cat = str((decision.get("category") if isinstance(decision, dict) else decision["category"]) or "FORGE").upper()
    title = str((decision.get("title") if isinstance(decision, dict) else decision["title"]) or "").strip()
    summary = str((decision.get("summary") if isinstance(decision, dict) else decision["summary"]) or "").strip()
    receipt = (decision.get("receipt_text") if isinstance(decision, dict) else decision["receipt_text"]) or ""

    if status == "pending":
        handler = str(
            (decision.get("handler_type") if isinstance(decision, dict) else decision["handler_type"]) or ""
        ).strip()
        payload_raw = decision.get("payload_json") if isinstance(decision, dict) else decision["payload_json"]
        if isinstance(payload_raw, str):
            try:
                payload_dict = json.loads(payload_raw)
            except Exception:
                payload_dict = {}
        elif isinstance(payload_raw, dict):
            payload_dict = payload_raw
        elif isinstance(decision, dict) and isinstance(decision.get("payload"), dict):
            payload_dict = decision["payload"]
        else:
            payload_dict = {}
        summary = _ensure_decision_action_clarity(summary, handler, payload_dict, card_title=title)

        return {
            "title": f"🛡️ {title}",
            "description": summary,
            "color": 0xF59E0B,
        }
    if status == "executing":
        return {
            "title": f"⏳ {title}",
            "description": summary,
            "color": 0x3B82F6,
            "footer": {"text": f"{cat} · Executing..."},
        }
    if status in ("approved", "edited_approved"):
        label = "Approved & Executed (Edited)" if status == "edited_approved" else "Approved & Executed"
        resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
        res_str = _now_pt_str(resolved_ts or time.time())
        desc = summary
        if receipt:
            desc = f"{desc}\n\n**Result:** {receipt}"
        return {
            "title": f"✅ {title}",
            "description": desc,
            "color": 0x10B981,
            "footer": {"text": f"{label} · {res_str}"},
        }
    if status == "dismissed":
        resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
        res_str = _now_pt_str(resolved_ts or time.time())
        return {
            "title": f"🛑 {title}",
            "description": f"~{summary}~",
            "color": 0x6B7280,
            "footer": {"text": f"Dismissed · {res_str}"},
        }
    if status == "expired":
        return {
            "title": f"⏱️ {title}",
            "description": f"~{summary}~",
            "color": 0x6B7280,
            "footer": {"text": "Expired without action"},
        }
    resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
    res_str = _now_pt_str(resolved_ts or time.time())
    desc = summary
    if receipt:
        desc = f"{desc}\n\n**Error:** {receipt[:200]}"
    return {
        "title": f"❌ {title}",
        "description": desc,
        "color": 0xEF4444,
        "footer": {"text": f"Failed · {res_str}"},
    }


def format_decision_card_text(decision: sqlite3.Row | dict) -> str:
    """Format the concise fallback Discord markdown text for a staged Decision Card."""
    status = (decision.get("status") if isinstance(decision, dict) else decision["status"]) or "pending"
    cat = str((decision.get("category") if isinstance(decision, dict) else decision["category"]) or "FORGE").upper()
    title = str((decision.get("title") if isinstance(decision, dict) else decision["title"]) or "").strip()
    summary = str((decision.get("summary") if isinstance(decision, dict) else decision["summary"]) or "").strip()
    receipt = (decision.get("receipt_text") if isinstance(decision, dict) else decision["receipt_text"]) or ""

    if status == "pending":
        handler = str(
            (decision.get("handler_type") if isinstance(decision, dict) else decision["handler_type"]) or ""
        ).strip()
        payload_raw = decision.get("payload_json") if isinstance(decision, dict) else decision["payload_json"]
        if isinstance(payload_raw, str):
            try:
                payload_dict = json.loads(payload_raw)
            except Exception:
                payload_dict = {}
        elif isinstance(payload_raw, dict):
            payload_dict = payload_raw
        elif isinstance(decision, dict) and isinstance(decision.get("payload"), dict):
            payload_dict = decision["payload"]
        else:
            payload_dict = {}
        summary = _ensure_decision_action_clarity(summary, handler, payload_dict, card_title=title)

        return f"🛡️ **{title}**\n{summary}"
    if status == "executing":
        return f"⏳ **{title}** [{cat} · Executing...]\n{summary}"
    if status in ("approved", "edited_approved"):
        label = "Approved & Executed (Edited)" if status == "edited_approved" else "Approved & Executed"
        resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
        res_str = _now_pt_str(resolved_ts or time.time())
        receipt_str = f"\n**Result:** {receipt}" if receipt else ""
        return f"✅ **{title}** [{label} · {res_str}]\n{summary}{receipt_str}"
    if status == "dismissed":
        resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
        res_str = _now_pt_str(resolved_ts or time.time())
        return f"🛑 **{title}** [Dismissed · {res_str}]\n~{summary}~"
    if status == "expired":
        return f"⏱️ **{title}** [Expired without action]\n~{summary}~"
    resolved_ts = decision.get("resolved_at") if isinstance(decision, dict) else decision["resolved_at"]
    res_str = _now_pt_str(resolved_ts or time.time())
    err_str = f"\n**Error:** {receipt[:200]}" if receipt else ""
    return f"❌ **{title}** [Failed · {res_str}]\n{summary}{err_str}"


def _post_decision_card_rest(
    decision_id: str,
    db_path: Path | str = FORGE_DB_PATH,
    token: Optional[str] = None,
) -> Optional[int]:
    """Post a staged Decision Card with interactive buttons via Discord REST API v10."""
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if not row:
            return None

    try:
        raw_title = row["title"]
    except Exception:
        raw_title = ""
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise ValueError(f"Decision Card {decision_id} has invalid or blank 'title'.")

    try:
        raw_summary = row["summary"]
    except Exception:
        raw_summary = ""
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        raise ValueError(f"Decision Card {decision_id} has invalid or blank 'summary'.")

    try:
        raw_handler = row["handler_type"]
    except Exception:
        raw_handler = ""
    handler_type = str(raw_handler or "").strip().lower()
    try:
        payload_raw = row["payload_json"]
    except Exception:
        payload_raw = {}
    if isinstance(payload_raw, str):
        try:
            payload = json.loads(payload_raw)
        except Exception:
            payload = {}
    elif isinstance(payload_raw, dict):
        payload = payload_raw
    else:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if handler_type in ("shell", "shell_cmd", "cmd", "bash"):
        ok_val, val_err = _validate_decision_shell_payload(handler_type, payload)
        if not ok_val:
            raise ValueError(f"Decision Card {decision_id} has invalid shell payload: {val_err}")

    token = token or _get_discord_token(
        for_forge_channel=(int(row["channel_id"]) == FORGE_CHANNEL_ID),
        for_channel_id=int(row["channel_id"]),
    )
    if not token or _is_live_discord_blocked(requests.post):
        return None

    embed_data = render_decision_card_embed(row)
    embed_title = str(embed_data.get("title") or "").strip()
    embed_desc = str(embed_data.get("description") or "").strip()
    if not embed_title:
        raise ValueError(f"Decision Card {decision_id} rendered an empty embed title.")
    if not embed_desc:
        raise ValueError(f"Decision Card {decision_id} rendered an empty embed description.")

    approve_label = _resolve_decision_approve_label(handler_type, payload)
    components = _build_decision_card_components(
        decision_id,
        handler_type,
        approve_label=approve_label,
    )
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    url = f"https://discord.com/api/v10/channels/{row['channel_id']}/messages"

    claim_ts = time.time()
    claim_cutoff = claim_ts - float(DECISION_POST_CLAIM_TTL_SECONDS)
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE forge_decisions
            SET post_claimed_at = ?
            WHERE id = ?
              AND status = 'pending'
              AND message_id IS NULL
              AND (post_claimed_at IS NULL OR post_claimed_at <= ?)
            """,
            (claim_ts, decision_id, claim_cutoff),
        )
        if cur.rowcount != 1:
            return None

    preview = _build_decision_card_push_preview(
        raw_title,
        raw_summary,
        forge_channel_id=int(row["channel_id"]),
    )
    final_payload = {"content": "", "embeds": [embed_data], "components": components}

    posted_msg_id: Optional[int] = None
    try:
        if preview and not _is_live_discord_blocked(requests.patch):
            preview_msg_id: Optional[int] = None
            try:
                resp1 = requests.post(
                    url,
                    headers=headers,
                    json={"content": preview, "allowed_mentions": {"parse": []}},
                    timeout=10,
                )
                if resp1.status_code < 300:
                    data1 = resp1.json()
                    raw_id = data1.get("id") if isinstance(data1, dict) else None
                    if raw_id is not None:
                        preview_msg_id = int(raw_id)
            except Exception as step1_err:
                print(f"[FORGE] Warning posting decision card preview {decision_id}: {step1_err}")
                preview_msg_id = None

            if preview_msg_id is not None:
                upgrade_ok = False
                try:
                    resp2 = requests.patch(
                        f"{url}/{preview_msg_id}",
                        headers=headers,
                        json=final_payload,
                        timeout=10,
                    )
                    if resp2.status_code < 300:
                        with get_db_connection(db_path) as conn:
                            conn.execute(
                                "UPDATE forge_decisions SET message_id = ?, post_claimed_at = NULL WHERE id = ?",
                                (preview_msg_id, decision_id),
                            )
                        posted_msg_id = preview_msg_id
                        upgrade_ok = True
                except Exception as step2_err:
                    print(f"[FORGE] Warning upgrading decision card preview {decision_id}: {step2_err}")
                if not upgrade_ok and not _is_live_discord_blocked(requests.delete):
                    try:
                        requests.delete(
                            f"{url}/{preview_msg_id}",
                            headers=headers,
                            timeout=10,
                        )
                    except Exception:
                        pass

        if posted_msg_id is None:
            resp = requests.post(
                url,
                headers=headers,
                json=final_payload,
                timeout=10,
            )
            if resp.status_code < 300:
                data = resp.json()
                raw_id = data.get("id") if isinstance(data, dict) else None
                if raw_id is not None:
                    msg_id = int(raw_id)
                    with get_db_connection(db_path) as conn:
                        conn.execute(
                            "UPDATE forge_decisions SET message_id = ?, post_claimed_at = NULL WHERE id = ?",
                            (msg_id, decision_id),
                        )
                    posted_msg_id = msg_id
    except Exception as e:
        print(f"[FORGE] Warning posting decision card {decision_id}: {e}")
    finally:
        if posted_msg_id is None:
            try:
                with get_db_connection(db_path) as conn:
                    conn.execute(
                        """
                        UPDATE forge_decisions
                        SET post_claimed_at = NULL
                        WHERE id = ? AND post_claimed_at = ? AND message_id IS NULL
                        """,
                        (decision_id, claim_ts),
                    )
            except Exception as release_err:
                print(f"[FORGE] Warning releasing decision card claim {decision_id}: {release_err}")

    if posted_msg_id is not None:
        try:
            from tools.channel_history import record_message

            card_title = raw_title.strip()
            card_summary = raw_summary.strip()
            embed_summary_text = f"🛡️ **{card_title}**\n{card_summary}"
            channel_id_int = int(row["channel_id"])
            ch_name = (
                "zero-chat"
                if channel_id_int == ZERO_CHAT_CHANNEL_ID
                else ("forge" if channel_id_int == FORGE_CHANNEL_ID else f"channel-{channel_id_int}")
            )
            record_message(
                channel_id=channel_id_int,
                channel_name=ch_name,
                author_name="Zero",
                is_bot=True,
                content="",
                msg_id=posted_msg_id,
                embed_summary=embed_summary_text,
            )
        except Exception as hist_err:
            print(f"[FORGE] Warning: Failed to record decision card in channel history: {hist_err}")
        return posted_msg_id
    return None


_DOCKER_COMPOSE_ALLOWED_ACTIONS: dict[str, list[str]] = {
    "up": ["up"],
    "up -d": ["up", "-d"],
    "start": ["start"],
    "stop": ["stop"],
    "pull": ["pull"],
    "restart": ["restart"],
}
_DOCKER_COMPOSE_SERVICE_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
STALE_EXECUTING_DECISION_TIMEOUT_SECONDS = 900.0
_SHELL_RECEIPT_NOISE_RE = re.compile(r"^(?:\[[^\]]+\]\s*)?(?:Warning|WARNING|DEBUG|INFO):")
_SHELL_RECEIPT_STRUCTURAL_LINES = frozenset({"{", "}", "[", "]", "},", "],"})


def _is_meaningful_receipt_line(line: str) -> bool:
    """Return True when a stripped shell line carries signal rather than noise or JSON punctuation."""
    return line not in _SHELL_RECEIPT_STRUCTURAL_LINES and not _SHELL_RECEIPT_NOISE_RE.match(line)


def _extract_last_line_from_text(text: str | None, *, require_meaningful: bool = True) -> str | None:
    """Return the last non-structural (and optionally non-noise) line from shell output text."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return None
    non_struct = [ln for ln in lines if ln not in _SHELL_RECEIPT_STRUCTURAL_LINES]
    if not non_struct:
        return None
    meaningful = [ln for ln in non_struct if not _SHELL_RECEIPT_NOISE_RE.match(ln)]
    if meaningful:
        return meaningful[-1]
    return None if require_meaningful else non_struct[-1]


def _extract_json_receipt_summary(text: str | None, *, is_error: bool) -> str | None:
    """Extract a concise human-readable summary from full or trailing JSON object shell output."""
    raw = (text or "").strip()
    if not raw:
        return None

    obj: dict[str, Any] | None = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            obj = parsed
    except Exception:
        decoder = json.JSONDecoder()
        pos = 0
        while True:
            idx = raw.find("{", pos)
            if idx == -1:
                break
            try:
                decoded, end_idx = decoder.raw_decode(raw, idx)
            except json.JSONDecodeError:
                pos = idx + 1
                continue
            if isinstance(decoded, dict) and not raw[end_idx:].strip():
                obj = decoded
                break
            pos = max(end_idx, idx + 1)

    if not isinstance(obj, dict):
        return None

    if is_error:
        for key in ("error", "message", "detail", "reason"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.split())

        nested_stderr = obj.get("stderr")
        if isinstance(nested_stderr, str) and nested_stderr.strip():
            line = _extract_last_line_from_text(nested_stderr, require_meaningful=True)
            if line:
                return line

        validation = obj.get("validation")
        if isinstance(validation, dict):
            val_errors = validation.get("errors")
            if isinstance(val_errors, list):
                parts = [str(item).strip() for item in val_errors if str(item).strip()]
                if parts:
                    return "; ".join(parts)

        nested_stdout = obj.get("stdout")
        if isinstance(nested_stdout, str) and nested_stdout.strip():
            line = _extract_last_line_from_text(nested_stdout, require_meaningful=True)
            if line:
                return line

        for fallback_text in (nested_stderr, nested_stdout):
            if isinstance(fallback_text, str) and fallback_text.strip():
                line = _extract_last_line_from_text(fallback_text, require_meaningful=False)
                if line:
                    return line
        return None

    for key in ("message", "summary", "receipt", "status"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())

    action = obj.get("action")
    ok_val = obj.get("ok")
    if isinstance(action, str) and action.strip() and isinstance(ok_val, bool):
        return f"{action.strip()} ({'ok' if ok_val else 'failed'})"
    return None


def _format_shell_decision_receipt(
    returncode: int,
    stdout: str | None,
    stderr: str | None,
    payload: dict | None = None,
) -> str:
    """Format a human-readable Decision Card receipt from shell command output."""
    if returncode == 0:
        if isinstance(payload, dict):
            custom_receipt = payload.get("success_receipt")
            if isinstance(custom_receipt, str) and custom_receipt.strip():
                return custom_receipt.strip()

        out_text = stdout if (stdout or "").strip() else (stderr or "")
        json_summary = _extract_json_receipt_summary(out_text, is_error=False)
        if json_summary:
            receipt_line = json_summary
        else:
            lines = [ln.strip() for ln in out_text.splitlines() if ln.strip()]
            non_struct = [ln for ln in lines if ln not in _SHELL_RECEIPT_STRUCTURAL_LINES]
            if not non_struct:
                return "Completed successfully."
            meaningful = [ln for ln in non_struct if _is_meaningful_receipt_line(ln)]
            receipt_line = meaningful[-1] if meaningful else non_struct[-1]
        if len(receipt_line) > 240:
            receipt_line = receipt_line[:237].rstrip() + "..."
        return receipt_line

    err_summary = (
        _extract_json_receipt_summary(stderr, is_error=True)
        or _extract_json_receipt_summary(stdout, is_error=True)
    )
    if err_summary:
        err_line = err_summary
    else:
        stderr_lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
        stdout_lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
        stderr_non_struct = [ln for ln in stderr_lines if ln not in _SHELL_RECEIPT_STRUCTURAL_LINES]
        stdout_non_struct = [ln for ln in stdout_lines if ln not in _SHELL_RECEIPT_STRUCTURAL_LINES]
        stderr_meaningful = [ln for ln in stderr_non_struct if _is_meaningful_receipt_line(ln)]
        stdout_meaningful = [ln for ln in stdout_non_struct if _is_meaningful_receipt_line(ln)]

        if stderr_meaningful:
            err_line = stderr_meaningful[-1]
        elif stdout_meaningful:
            err_line = stdout_meaningful[-1]
        elif stderr_non_struct:
            err_line = stderr_non_struct[-1]
        elif stdout_non_struct:
            err_line = stdout_non_struct[-1]
        else:
            return f"Failed (exit {returncode})."

    return f"Failed (exit {returncode}): {err_line[:220]}"


def _normalize_email_addresses(value: Any) -> str:
    """Normalize an email address field (str or list/tuple of str) without length truncation."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v).strip() for v in value if v is not None and str(v).strip())
    if value is None:
        return ""
    return str(value).strip()


def _build_send_mail_cmd(payload: dict) -> tuple[list[str], str]:
    """Build subprocess argv and normalized recipient string for tools/send_mail.py."""
    to_addr = _normalize_email_addresses(payload.get("to"))
    subj = str(payload.get("subject") or "")
    raw_body = payload.get("body")
    if raw_body is None:
        raw_body = payload.get("text")
    body = "" if raw_body is None else str(raw_body)

    cmd = [
        sys.executable,
        str(WORKSPACE_DIR / "tools" / "send_mail.py"),
        "--to",
        to_addr,
        "--subject",
        subj,
        "--body",
        body,
    ]

    cc_addr = _normalize_email_addresses(payload.get("cc"))
    if cc_addr:
        cmd.extend(["--cc", cc_addr])

    raw_attachments = payload.get("attachments")
    if not raw_attachments:
        raw_attachments = payload.get("attach")
    if isinstance(raw_attachments, (list, tuple)):
        attachment_items = raw_attachments
    elif raw_attachments is not None:
        attachment_items = [raw_attachments]
    else:
        attachment_items = []
    for item in attachment_items:
        if item is None:
            continue
        path_str = str(item).strip()
        if path_str:
            cmd.extend(["--attach", path_str])

    raw_thread_id = payload.get("thread_id")
    if raw_thread_id is None or not str(raw_thread_id).strip():
        raw_thread_id = payload.get("threadId")
    thread_id_val = str(raw_thread_id).strip() if raw_thread_id is not None else ""
    if thread_id_val:
        cmd.extend(["--thread-id", thread_id_val])

    raw_from = payload.get("from_email")
    if raw_from is None or not str(raw_from).strip():
        raw_from = payload.get("from")
    from_val = str(raw_from).strip() if raw_from is not None else ""
    if from_val:
        cmd.extend(["--from", from_val])

    if payload.get("is_draft") or payload.get("draft"):
        cmd.append("--draft")

    return cmd, to_addr


def execute_approval_card(
    decision_id: str,
    user_id: int = OWNER_USER_ID,
    override_payload: Optional[dict] = None,
    db_path: Path | str = FORGE_DB_PATH,
) -> dict:
    """Deterministically execute a human-approved Decision Card payload with FORGE_APPROVED_CARD_EXECUTION=1."""
    if int(user_id) != OWNER_USER_ID:
        return {"ok": False, "error": "Unauthorized user ID."}

    exec_start_ts = time.time()
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if not row:
            return {"ok": False, "error": f"Decision {decision_id} not found."}
        is_reload_card = row["handler_type"] == "bridge_reload"
        if is_reload_card and row["status"] in ("pending", "expired"):
            cur = conn.execute(
                "UPDATE forge_decisions SET status = 'executing', executing_started_at = ? "
                "WHERE id = ? AND status IN ('pending', 'expired')",
                (exec_start_ts, decision_id),
            )
            if cur.rowcount == 0:
                return {"ok": False, "error": f"Decision {decision_id} is already executing."}
        else:
            if row["status"] != "pending":
                fresh = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone() or row
                return {
                    "ok": False,
                    "error": f"Decision {decision_id} is already {row['status']}.",
                    "formatted_card": format_decision_card_text(fresh),
                    "formatted_embed": render_decision_card_embed(fresh),
                }
            effective_expires_at = float(row["expires_at"])
            if (row["handler_type"] or "").strip().lower() == "brief_proposal":
                ev_ts = _extract_brief_proposal_event_start_ts(row["payload_json"])
                if ev_ts is not None:
                    effective_expires_at = min(effective_expires_at, ev_ts)
            if time.time() > effective_expires_at:
                conn.execute(
                    "UPDATE forge_decisions SET status = 'expired', resolved_at = ? WHERE id = ? AND status = 'pending'",
                    (time.time(), decision_id),
                )
                fresh = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone() or row
                return {
                    "ok": False,
                    "error": f"Decision {decision_id} has expired.",
                    "formatted_card": format_decision_card_text(fresh),
                    "formatted_embed": render_decision_card_embed(fresh),
                }

            cur = conn.execute(
                "UPDATE forge_decisions SET status = 'executing', executing_started_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (exec_start_ts, decision_id),
            )
            if cur.rowcount == 0:
                return {"ok": False, "error": f"Decision {decision_id} is already executing."}

        original_payload = json.loads(row["payload_json"] or "{}")
        payload = override_payload if override_payload is not None else original_payload
        if override_payload is not None:
            conn.execute(
                "UPDATE forge_decisions SET payload_json = ? WHERE id = ?",
                (json.dumps(override_payload), decision_id),
            )

    handler = row["handler_type"]
    ok = False
    receipt = ""
    reload_target_agent: Optional[str] = None
    env = os.environ.copy()
    env["FORGE_APPROVED_CARD_EXECUTION"] = "1"

    try:
        if handler in ("shell", "shell_cmd", "cmd", "bash"):
            cmd = payload.get("command", "")
            cwd = payload.get("cwd", "/workspace")
            timeout_sec = int(payload.get("timeout", 180) or 180)
            proc = subprocess.run(cmd, shell=True, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout_sec)
            ok = proc.returncode == 0
            receipt = _format_shell_decision_receipt(proc.returncode, proc.stdout, proc.stderr, payload)

        elif handler == "send_mail":
            cmd, to_addr = _build_send_mail_cmd(payload)
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
            ok = proc.returncode == 0
            receipt = f"Email dispatched to `{to_addr}`" if ok else f"send_mail failed: {proc.stderr[:160]}"

        elif handler == "docker_compose":
            service = str(payload.get("service") or "").strip()
            action = " ".join(str(payload.get("action", "up -d") or "").split())
            compose_dir = str(payload.get("compose_dir") or "/docker").strip() or "/docker"
            compose_file = str(payload.get("compose_file") or "").strip()
            requested_host = str(payload.get("host") or "").strip()
            if action not in _DOCKER_COMPOSE_ALLOWED_ACTIONS:
                ok = False
                receipt = (
                    f"Rejected disallowed docker_compose action `{action}` "
                    f"(allowed: {', '.join(sorted(_DOCKER_COMPOSE_ALLOWED_ACTIONS))})"
                )
            elif not service or service.startswith("-") or not _DOCKER_COMPOSE_SERVICE_RE.fullmatch(service):
                ok = False
                receipt = f"Rejected invalid docker_compose service name `{service}`"
            elif compose_file and (compose_file.startswith("-") or any(ch in compose_file for ch in "\n\r\x00")):
                ok = False
                receipt = f"Rejected invalid docker_compose file path `{compose_file}`"
            else:
                action_tokens = _DOCKER_COMPOSE_ALLOWED_ACTIONS[action]
                compose_file_tokens = ["-f", compose_file] if compose_file else []
                argv = ["docker", "compose", *compose_file_tokens, *action_tokens, service]
                cmd_display = " ".join(argv)
                use_local_docker = bool(shutil.which("docker")) and not requested_host
                if use_local_docker:
                    proc = subprocess.run(
                        argv,
                        shell=False,
                        cwd=compose_dir,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    ok = proc.returncode == 0
                    receipt = f"`{cmd_display}` succeeded" if ok else f"`{cmd_display}` failed: {proc.stderr[:160]}"
                else:
                    from tools import nas_config

                    host_key = requested_host.lower()
                    if host_key in ("host1", "host_1", "nas1"):
                        target_host = nas_config.HOST_1_IP
                    elif host_key in ("", "host2", "host_2", "nas2"):
                        target_host = nas_config.HOST_2_IP
                    else:
                        target_host = requested_host

                    quoted_argv = " ".join(shlex.quote(tok) for tok in argv)
                    remote_cmd = f"export PATH=/usr/local/bin:$PATH && cd {shlex.quote(compose_dir)} && {quoted_argv}"
                    prev_approved = os.environ.get("FORGE_APPROVED_CARD_EXECUTION")
                    os.environ["FORGE_APPROVED_CARD_EXECUTION"] = "1"
                    try:
                        rc, _stdout, stderr = nas_config.run_ssh(target_host, remote_cmd, timeout=60)
                    finally:
                        if prev_approved is None:
                            os.environ.pop("FORGE_APPROVED_CARD_EXECUTION", None)
                        else:
                            os.environ["FORGE_APPROVED_CARD_EXECUTION"] = prev_approved
                    ok = rc == 0
                    receipt = (
                        f"`{cmd_display}` succeeded via SSH"
                        if ok
                        else f"`{cmd_display}` failed via SSH (exit {rc}): {(stderr or '')[:160]}"
                    )

        elif handler == "gh_merge":
            pr_num = int(payload["pr_number"])
            repo_dir = payload.get("repo", "/workspace")
            from tools.repo_ops import merge_pr_and_cleanup
            res = merge_pr_and_cleanup(Path(repo_dir), pr_num)
            ok = bool(res.get("merged"))
            receipt = f"Merged PR #{pr_num} in `{Path(repo_dir).name}`"

        elif handler == "bridge_reload":
            target_agent = _resolve_reload_decision_agent({"payload": payload, "channel_id": row["channel_id"]})
            reload_target_agent = target_agent
            if target_agent == "all" or (target_agent == "ivy" and not _is_restart_container_payload(payload)):
                from tools.bridge_commands import queue_bridge_reload_request

                q_kwargs: dict[str, Any] = {
                    "reason": str(payload.get("reason") or f"Approved Decision Card {decision_id}"),
                    "build_id": payload.get("build_id"),
                    "initiator": "decision_card",
                }
                if DATA_DIR != (WORKSPACE_DIR / "data"):
                    q_kwargs["data_dir"] = DATA_DIR
                target_list = ["zero", "vulcan", "ivy"] if target_agent == "all" else ["ivy"]
                q_res = queue_bridge_reload_request(target_list, **q_kwargs)
                ok = bool(q_res.get("queued"))
                if target_agent == "all":
                    receipt = (
                        "Queued idle-gated in-place reload for Zero, Vulcan, and Ivy"
                        if ok
                        else "Failed to queue idle-gated in-place reload for Zero, Vulcan, and Ivy"
                    )
                else:
                    receipt = (
                        "Queued Ivy in-place bridge reload (applies when idle)"
                        if ok
                        else "Failed to queue Ivy in-place bridge reload"
                    )
            elif target_agent in ("zero", "vulcan"):
                flag_name = "reload_vulcan.flag" if target_agent == "vulcan" else "reload_bridge.flag"
                ts_str = str(time.time())
                reload_flag = DATA_DIR / flag_name
                reload_flag.parent.mkdir(parents=True, exist_ok=True)
                reload_flag.write_text(ts_str, encoding="utf-8")
                ws_reload_flag = Path("/workspace/data") / flag_name
                if ws_reload_flag != reload_flag:
                    try:
                        ws_reload_flag.parent.mkdir(parents=True, exist_ok=True)
                        ws_reload_flag.write_text(ts_str, encoding="utf-8")
                    except Exception:
                        pass
                ok = True
                receipt = (
                    "Triggered Vulcan in-place bridge reload (applies within 15s)"
                    if target_agent == "vulcan"
                    else "Triggered Zero in-place bridge reload"
                )
            else:
                try:
                    from tools import nas_config
                except ImportError:
                    import nas_config  # type: ignore

                h2_docker_root = getattr(nas_config, "HOST_2_DOCKER_ROOT", None) or nas_config.DOCKER_ROOT
                ivy_compose_dir = (os.environ.get("IVY_COMPOSE_DIR") or "").strip() or f"{h2_docker_root}/discord-ivy-agent"
                ivy_compose_file = (
                    (os.environ.get("IVY_COMPOSE_FILE") or "").strip() or f"{ivy_compose_dir}/docker-compose.yml"
                )
                ivy_service = (os.environ.get("IVY_COMPOSE_SERVICE") or "").strip() or "ivy-baseball-agent"
                remote_cmd = (
                    f"export PATH=/usr/local/bin:$PATH && cd {shlex.quote(ivy_compose_dir)} && "
                    f"docker compose -f {shlex.quote(ivy_compose_file)} restart {shlex.quote(ivy_service)}"
                )
                prev_approved = os.environ.get("FORGE_APPROVED_CARD_EXECUTION")
                os.environ["FORGE_APPROVED_CARD_EXECUTION"] = "1"
                try:
                    rc, _stdout, stderr = nas_config.run_ssh(nas_config.HOST_2_IP, remote_cmd, timeout=60)
                finally:
                    if prev_approved is None:
                        os.environ.pop("FORGE_APPROVED_CARD_EXECUTION", None)
                    else:
                        os.environ["FORGE_APPROVED_CARD_EXECUTION"] = prev_approved
                ok = rc == 0
                err_detail = (stderr or "").strip()[:160]
                receipt = (
                    "Restarted Ivy bridge cleanly via Host 2 Docker Compose"
                    if ok
                    else (
                        f"Ivy Docker Compose restart failed (exit {rc}): {err_detail}"
                        if err_detail
                        else f"Ivy Docker Compose restart failed (exit {rc})"
                    )
                )

        elif handler == "file_delete":
            cmd = payload.get("command", "")
            paths = payload.get("paths") or payload.get("files") or ([] if not payload.get("path") else [payload["path"]])
            if cmd:
                cwd = payload.get("cwd", "/workspace")
                proc = subprocess.run(cmd, shell=True, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
                ok = proc.returncode == 0
                out = (proc.stdout or proc.stderr or "").strip()
                receipt = f"Deleted via `{cmd[:80]}`" if ok else f"Exit {proc.returncode}: {out[:160]}"
            elif paths and payload.get("auto_delete"):
                removed = []
                for p_str in paths:
                    p_obj = Path(p_str)
                    if p_obj.is_dir():
                        shutil.rmtree(p_obj)
                        removed.append(str(p_obj))
                    elif p_obj.exists() or p_obj.is_symlink():
                        p_obj.unlink()
                        removed.append(str(p_obj))
                ok = True
                receipt = f"Deleted {len(removed)} path(s): `{', '.join(removed)[:120]}`"
            else:
                ok = True
                target_label = ", ".join(str(x) for x in paths) if paths else str(payload.get("target", "target files"))
                receipt = f"Approved file deletion for `{target_label[:120]}`"

        elif handler == "forge_enqueue":
            plan_file = payload.get("plan_file") or payload.get("plan_path")
            plan_data = payload.get("plan")
            if plan_file and not plan_data:
                p_obj = Path(plan_file)
                if not p_obj.is_absolute():
                    p_obj = WORKSPACE_DIR / p_obj
                plan_data = json.loads(p_obj.read_text(encoding="utf-8"))
            if not isinstance(plan_data, dict):
                ok = False
                receipt = "forge_enqueue payload requires 'plan_file' or 'plan' dict."
            else:
                allow_overlap = bool(payload.get("allow_overlap", False))
                enq_res = enqueue_build(
                    plan_data,
                    db_path=db_path,
                    post_widget=True,
                    allow_overlap=allow_overlap,
                    check_approval_gate=False,
                )
                ok = bool(enq_res.get("ok"))
                if ok:
                    chunk_count = int(enq_res.get("chunk_count", 1) or 1)
                    chunk_label = "1 chunk" if chunk_count == 1 else f"{chunk_count} chunks"
                    receipt = f"Queued build ({chunk_label}) in <#{FORGE_CHANNEL_ID}>"
                else:
                    receipt = f"FORGE enqueue failed: {enq_res.get('error', 'unknown error')}"

        elif handler == "brief_proposal":
            from tools.brief.gate import handle_forge_decision_approve

            gate_res = handle_forge_decision_approve(original_payload, edited_payload=override_payload)
            ok = bool(gate_res.get("ok"))
            if ok:
                rec = gate_res.get("receipt") if isinstance(gate_res.get("receipt"), dict) else {}
                cal_action = str(gate_res.get("action") or original_payload.get("action") or "calendar")
                summary_txt = str(rec.get("summary") or "").strip()
                dry_tag = " [DRY-RUN]" if rec.get("dry_run") else ""
                if summary_txt:
                    receipt = f"BRIEF `{cal_action}`{dry_tag} executed ({summary_txt})"
                else:
                    receipt = f"BRIEF `{cal_action}`{dry_tag} executed"
            else:
                receipt = str(
                    gate_res.get("error")
                    or f"BRIEF gate execution failed ({gate_res.get('status', 'error')})"
                )

        elif (handler or "").strip().lower() == "wake":
            ok = True
            receipt = "Wake prompt queued"

        elif (handler or "").strip().lower() in ("noop", "approval"):
            ok = False
            receipt = f"Unsupported no-op handler_type: {handler} (Decision Cards must execute a real action)"

        else:
            ok = False
            receipt = f"Unsupported handler_type: {handler}"
    except Exception as e:
        ok = False
        receipt = str(e)

    final_status = ("edited_approved" if override_payload is not None else "approved") if ok else "failed"
    now = time.time()
    fenced_out = False
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE forge_decisions SET status = ?, resolved_at = ?, receipt_text = ? "
            "WHERE id = ? AND status = 'executing' AND executing_started_at = ?",
            (final_status, now, receipt, decision_id, exec_start_ts),
        )
        fenced_out = cur.rowcount == 0
        updated_row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()

    if fenced_out:
        actual_status = updated_row["status"] if updated_row else "unknown"
        actual_receipt = updated_row["receipt_text"] if updated_row else ""
        return {
            "ok": False,
            "fenced": True,
            "decision_id": decision_id,
            "handler_type": handler,
            "channel_id": int(row["channel_id"]),
            "status": actual_status,
            "receipt": actual_receipt,
            "error": (
                f"Decision {decision_id} completion fenced out: state changed to '{actual_status}' "
                f"while executing ({actual_receipt or 'recovered or superseded'})."
            ),
            "formatted_card": format_decision_card_text(updated_row) if updated_row else "",
            "formatted_embed": render_decision_card_embed(updated_row) if updated_row else {},
        }

    if ok and handler == "bridge_reload":
        try:
            clear_pending_reload_decisions_for_agent(
                agent_name=_resolve_reload_decision_agent(updated_row or row),
                reason=f"Superseded by approved reload {decision_id}",
                exclude_decision_id=decision_id,
                db_path=db_path,
            )
        except Exception:
            pass

    res_dict = {
        "ok": ok,
        "decision_id": decision_id,
        "handler_type": handler,
        "channel_id": int(row["channel_id"]),
        "status": final_status,
        "receipt": receipt,
        "formatted_card": format_decision_card_text(updated_row) if updated_row else "",
        "formatted_embed": render_decision_card_embed(updated_row) if updated_row else {},
    }
    if handler == "bridge_reload":
        res_dict["target_agent"] = reload_target_agent or _resolve_reload_decision_agent(updated_row or row)
    if not ok:
        res_dict["error"] = receipt
    if isinstance(row, dict):
        raw_wake = row.get("wake_prompt", "")
    else:
        raw_wake = row["wake_prompt"] if "wake_prompt" in row.keys() else ""
    row_wake_prompt = str(raw_wake or "").strip()
    if row_wake_prompt:
        if ok:
            res_dict["wake_prompt"] = row_wake_prompt
        else:
            res_dict["wake_prompt_suppressed"] = True
    return res_dict


def execute_decision(
    decision_id: str,
    user_id: int = OWNER_USER_ID,
    override_payload: Optional[dict] = None,
    db_path: Path | str = FORGE_DB_PATH,
) -> dict:
    """Deterministically execute a staged Decision Card payload in <1s with zero LLM tokens."""
    return execute_approval_card(
        decision_id=decision_id,
        user_id=user_id,
        override_payload=override_payload,
        db_path=db_path,
    )


execute_decision_card = execute_decision


def dismiss_decision(
    decision_id: str,
    user_id: int = OWNER_USER_ID,
    note: str = "",
    db_path: Path | str = FORGE_DB_PATH,
) -> dict:
    """Dismiss a pending Decision Card without executing its payload."""
    if int(user_id) != OWNER_USER_ID:
        return {"ok": False, "error": "Unauthorized user ID."}
    clean_note = str(note or "").strip()
    receipt_text = f"Dismissed by user: {clean_note[:200]}" if clean_note else "Dismissed by user"
    now = time.time()
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if not row:
            return {"ok": False, "error": "Decision not found."}
        cur = conn.execute(
            "UPDATE forge_decisions SET status = 'dismissed', resolved_at = ?, receipt_text = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, receipt_text, decision_id),
        )
        updated_row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if cur.rowcount == 0:
            cur_status = updated_row["status"] if updated_row else row["status"]
            return {
                "ok": False,
                "error": f"Decision {decision_id} cannot be dismissed (current status: {cur_status}).",
                "status": cur_status,
                "formatted_card": format_decision_card_text(updated_row) if updated_row else "",
                "formatted_embed": render_decision_card_embed(updated_row) if updated_row else {},
            }

    if row["handler_type"] == "brief_proposal":
        try:
            from tools.brief.gate import handle_forge_decision_dismiss

            handle_forge_decision_dismiss(json.loads(row["payload_json"] or "{}"), note=clean_note)
        except Exception:
            pass

    return {
        "ok": True,
        "decision_id": decision_id,
        "status": "dismissed",
        "note": clean_note,
        "formatted_card": format_decision_card_text(updated_row) if updated_row else "",
        "formatted_embed": render_decision_card_embed(updated_row) if updated_row else {},
    }


def _resolve_reload_decision_agent(row_or_dict: sqlite3.Row | dict) -> str:
    """Resolve the owning agent ('zero', 'vulcan', 'ivy', or 'all') for a bridge_reload Decision Card."""
    row_dict = dict(row_or_dict) if not isinstance(row_or_dict, dict) else row_or_dict
    payload_raw = row_dict.get("payload_json")
    payload_dict: dict[str, Any] = {}
    if isinstance(payload_raw, str) and payload_raw.strip():
        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict):
                payload_dict = parsed
        except Exception:
            payload_dict = {}
    elif isinstance(payload_raw, dict):
        payload_dict = payload_raw
    elif isinstance(row_dict.get("payload"), dict):
        payload_dict = row_dict["payload"]

    target_agent = str(payload_dict.get("target_agent") or "").strip().lower()
    if target_agent in ("zero", "vulcan", "ivy", "all"):
        return target_agent

    try:
        cid = int(row_dict.get("channel_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    if cid == FORGE_CHANNEL_ID:
        return "vulcan"
    if cid == BASEBALL_CHANNEL_ID:
        return "ivy"
    return "zero"


def clear_pending_reload_decisions_for_agent(
    agent_name: Optional[str] = None,
    reason: str = "Agent reloaded",
    exclude_decision_id: Optional[str] = None,
    db_path: Path | str = FORGE_DB_PATH,
    update_discord: bool = True,
) -> list[str]:
    """Auto-dismiss all pending bridge_reload Decision Cards belonging to the specified agent."""
    if agent_name is not None and str(agent_name).strip():
        raw_agent = str(agent_name).strip().lower()
        if raw_agent in ("zero", "vulcan", "ivy", "all"):
            target_agent = raw_agent
        elif "vulcan" in raw_agent:
            target_agent = "vulcan"
        elif "ivy" in raw_agent:
            target_agent = "ivy"
        elif "zero" in raw_agent:
            target_agent = "zero"
        else:
            target_agent = raw_agent
    else:
        target_agent = _get_current_agent_key()

    now = time.time()
    clean_reason = str(reason or "Agent reloaded").strip()[:120]
    if target_agent == "all":
        receipt_text = f"Auto-cleared: All bridges reloaded ({clean_reason})"
        match_agents = {"zero", "vulcan", "ivy", "all"}
    else:
        receipt_text = f"Auto-cleared: {target_agent.title()} reloaded ({clean_reason})"
        match_agents = {target_agent}
    cleared_ids: list[str] = []
    cleared_rows: list[dict] = []

    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM forge_decisions WHERE handler_type = 'bridge_reload' AND status = 'pending'"
        ).fetchall()
        for r in rows:
            dec_id = r["id"]
            if exclude_decision_id and dec_id == exclude_decision_id:
                continue
            if _resolve_reload_decision_agent(r) not in match_agents:
                continue
            cur = conn.execute(
                "UPDATE forge_decisions SET status = 'dismissed', resolved_at = ?, receipt_text = ? "
                "WHERE id = ? AND status = 'pending'",
                (now, receipt_text, dec_id),
            )
            if cur.rowcount > 0:
                cleared_ids.append(dec_id)
                updated_r = dict(r)
                updated_r["status"] = "dismissed"
                updated_r["resolved_at"] = now
                updated_r["receipt_text"] = receipt_text
                cleared_rows.append(updated_r)

    if update_discord and cleared_rows and not _is_live_discord_blocked(requests.patch):
        for r in cleared_rows:
            dec_id = r.get("id")
            msg_id = r.get("message_id")
            ch_id = r.get("channel_id")
            if not msg_id or not ch_id:
                continue
            try:
                cid_int = int(ch_id)
            except (TypeError, ValueError):
                continue
            token = _get_discord_token(
                for_forge_channel=(cid_int == FORGE_CHANNEL_ID),
                for_channel_id=cid_int,
            )
            if not token:
                print(
                    f"[FORGE] Warning: missing Discord token to edit auto-cleared reload card {dec_id} in channel {cid_int}"
                )
                continue
            headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
            embed_data = render_decision_card_embed(r)
            url = f"https://discord.com/api/v10/channels/{cid_int}/messages/{msg_id}"
            try:
                resp = requests.patch(
                    url,
                    headers=headers,
                    json={"content": "", "embeds": [embed_data], "components": []},
                    timeout=5,
                )
                if isinstance(getattr(resp, "status_code", None), int) and resp.status_code >= 400:
                    print(
                        f"[FORGE] Warning: failed to edit auto-cleared reload card {dec_id} in channel {cid_int} (HTTP {resp.status_code})"
                    )
            except Exception as exc:
                print(
                    f"[FORGE] Warning: exception editing auto-cleared reload card {dec_id} in channel {cid_int}: {exc}"
                )

    if cleared_ids:
        try:
            sync_forge_channel_header(db_path=db_path)
        except Exception:
            pass

    return cleared_ids


def _recover_stale_executing_decisions_in_conn(
    conn: sqlite3.Connection,
    now: float,
    stale_seconds: float = STALE_EXECUTING_DECISION_TIMEOUT_SECONDS,
) -> list[dict]:
    """Mark decisions stuck in 'executing' longer than stale_seconds as 'failed' and return updated row dicts."""
    cutoff = now - float(stale_seconds)
    has_exec_started = True
    try:
        stale_rows = conn.execute(
            "SELECT * FROM forge_decisions WHERE status = 'executing' AND COALESCE(executing_started_at, created_at) < ?",
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        has_exec_started = False
        stale_rows = conn.execute(
            "SELECT * FROM forge_decisions WHERE status = 'executing' AND created_at < ?",
            (cutoff,),
        ).fetchall()

    recovered: list[dict] = []
    receipt = "Execution interrupted or timed out (recovered from stale executing state)"
    for r in stale_rows:
        if has_exec_started:
            exec_ts = r["executing_started_at"]
            if exec_ts is not None:
                cur = conn.execute(
                    "UPDATE forge_decisions SET status = 'failed', resolved_at = ?, receipt_text = ? "
                    "WHERE id = ? AND status = 'executing' AND executing_started_at = ?",
                    (now, receipt, r["id"], exec_ts),
                )
            else:
                cur = conn.execute(
                    "UPDATE forge_decisions SET status = 'failed', resolved_at = ?, receipt_text = ? "
                    "WHERE id = ? AND status = 'executing' AND executing_started_at IS NULL",
                    (now, receipt, r["id"]),
                )
        else:
            cur = conn.execute(
                "UPDATE forge_decisions SET status = 'failed', resolved_at = ?, receipt_text = ? "
                "WHERE id = ? AND status = 'executing'",
                (now, receipt, r["id"]),
            )
        if cur.rowcount > 0:
            updated_r = dict(r)
            updated_r["status"] = "failed"
            updated_r["resolved_at"] = now
            updated_r["receipt_text"] = receipt
            recovered.append(updated_r)
    return recovered


def recover_stale_executing_decisions(
    db_path: Path | str = FORGE_DB_PATH,
    stale_seconds: float = STALE_EXECUTING_DECISION_TIMEOUT_SECONDS,
) -> list[str]:
    """Recover Decision Cards stuck in 'executing' longer than stale_seconds (default 15 minutes)."""
    now = time.time()
    with get_db_connection(db_path) as conn:
        recovered_rows = _recover_stale_executing_decisions_in_conn(conn, now=now, stale_seconds=stale_seconds)
    return [r["id"] for r in recovered_rows]


def expire_stale_decisions(
    db_path: Path | str = FORGE_DB_PATH,
    stale_executing_seconds: float = STALE_EXECUTING_DECISION_TIMEOUT_SECONDS,
) -> list[str]:
    """Expire pending Decision Cards whose TTL has passed and recover stale 'executing' decisions."""
    now = time.time()
    expired_ids = []
    expired_rows = []
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM forge_decisions WHERE status = 'pending' AND (expires_at < ? OR handler_type = 'brief_proposal')",
            (now,),
        ).fetchall()
        for r in rows:
            is_expired = float(r["expires_at"]) < now
            if not is_expired and (r["handler_type"] or "").strip().lower() == "brief_proposal":
                ev_ts = _extract_brief_proposal_event_start_ts(r["payload_json"])
                if ev_ts is not None and ev_ts <= now:
                    is_expired = True
            if not is_expired:
                continue
            cur = conn.execute(
                "UPDATE forge_decisions SET status = 'expired', resolved_at = ? WHERE id = ? AND status = 'pending'",
                (now, r["id"]),
            )
            if cur.rowcount > 0:
                expired_ids.append(r["id"])
                updated_r = dict(r)
                updated_r["status"] = "expired"
                updated_r["resolved_at"] = now
                expired_rows.append(updated_r)

        recovered_exec = _recover_stale_executing_decisions_in_conn(
            conn, now=now, stale_seconds=stale_executing_seconds
        )
        for r in recovered_exec:
            expired_ids.append(r["id"])
            expired_rows.append(r)

    if expired_rows:
        for r in expired_rows:
            msg_id = r.get("message_id")
            ch_id = r.get("channel_id")
            if msg_id and ch_id:
                token = _get_discord_token(
                    for_forge_channel=(int(ch_id) == FORGE_CHANNEL_ID),
                    for_channel_id=int(ch_id),
                )
                if not token:
                    continue
                headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
                decision_id = r["id"]
                embed_data = render_decision_card_embed(r)
                raw_handler = str(r.get("handler_type") or "")
                try:
                    raw_payload_obj = json.loads(r.get("payload_json") or "{}")
                    payload_dict = raw_payload_obj if isinstance(raw_payload_obj, dict) else {}
                except Exception:
                    payload_dict = {}
                approve_label = _resolve_decision_approve_label(raw_handler, payload_dict)
                components = _build_decision_card_components(
                    decision_id, raw_handler, disabled=True, approve_label=approve_label
                )
                url = f"https://discord.com/api/v10/channels/{ch_id}/messages/{msg_id}"
                if _is_live_discord_blocked(requests.patch):
                    continue
                try:
                    requests.patch(
                        url,
                        headers=headers,
                        json={"content": "", "embeds": [embed_data], "components": components},
                        timeout=5,
                    )
                except Exception:
                    pass

    return expired_ids


class ForgeDecisionEditModal(discord.ui.Modal):
    """Native Discord Modal allowing Ryan to edit staged action parameters before execution."""

    def __init__(self, decision_id: str, current_payload: dict, db_path: Path | str = FORGE_DB_PATH):
        super().__init__(title="Edit Staged Action")
        self.decision_id = decision_id
        self.db_path = db_path
        self.payload_input = discord.ui.TextInput(
            label="Action Payload (JSON)",
            style=discord.TextStyle.paragraph,
            default=json.dumps(current_payload, indent=2)[:3900],
            required=True,
        )
        self.add_item(self.payload_input)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        try:
            new_payload = json.loads(self.payload_input.value)
        except Exception as e:
            await interaction.followup.send(f"⚠️ Invalid JSON in edited payload: `{e}`", ephemeral=True)
            return

        if interaction.message:
            try:
                view = discord.ui.View.from_message(interaction.message)
                for item in view.children:
                    item.disabled = True
                await interaction.message.edit(view=view)
            except Exception:
                pass

        res = await asyncio.to_thread(
            execute_decision,
            self.decision_id,
            user_id=interaction.user.id,
            override_payload=new_payload,
            db_path=self.db_path,
        )
        if interaction.message:
            try:
                view = discord.ui.View.from_message(interaction.message)
                for item in view.children:
                    item.disabled = True
                if res.get("formatted_embed"):
                    embed = discord.Embed.from_dict(res["formatted_embed"])
                    await interaction.message.edit(content="", embed=embed, view=view)
                elif res.get("formatted_card"):
                    await interaction.message.edit(content=res["formatted_card"], view=view)
            except Exception:
                pass


def _format_modal_label(prefix: str, text: str, max_len: int = 45) -> str:
    """Format a Discord modal TextInput label guaranteed to fit within max_len characters."""
    clean_prefix = str(prefix or "")
    clean_text = " ".join(str(text or "").split())
    if not clean_text:
        raw = clean_prefix.rstrip(": ").strip() or "Field"
    else:
        raw = f"{clean_prefix}{clean_text}"
    if len(raw) <= max_len:
        return raw
    if max_len <= 3:
        return raw[:max_len]
    return raw[: max_len - 3].rstrip() + "..."


def _summarize_chunk_for_edit_modal(chunk: dict, max_len: int = 900) -> str:
    """Build a clean plain-English summary of a ForgePlan chunk for Discord modal editing."""
    if not isinstance(chunk, dict):
        return ""
    title = " ".join(str(chunk.get("title") or "").split())
    instr = str(
        chunk.get("instructions")
        or chunk.get("description")
        or chunk.get("prompt")
        or chunk.get("objective")
        or ""
    ).strip()
    files = _normalize_file_list(chunk.get("target_files") or chunk.get("files") or [])

    lines: list[str] = []
    if title:
        lines.append(title)
    if instr:
        clean_instr = re.sub(r"\n{3,}", "\n\n", instr)
        if not title or clean_instr.casefold() != title.casefold():
            lines.append(clean_instr)
    if files:
        file_preview = ", ".join(files[:5])
        if len(files) > 5:
            file_preview += f" (+{len(files) - 5} more)"
        lines.append(f"Files: {file_preview}")

    summary = "\n".join(lines).strip()
    if len(summary) <= max_len:
        return summary
    if max_len <= 3:
        return summary[:max_len]
    return summary[: max_len - 3].rstrip() + "..."


def _load_plan_chunks_from_payload(current_payload: dict) -> tuple[dict, list[dict]]:
    """Load the ForgePlan dict and its chunk list from a forge_enqueue Decision Card payload."""
    if not isinstance(current_payload, dict):
        return {}, []
    plan_data = current_payload.get("plan")
    plan_file = current_payload.get("plan_file") or current_payload.get("plan_path")
    if plan_file and not (isinstance(plan_data, dict) and plan_data):
        try:
            p_obj = Path(str(plan_file).strip())
            if not p_obj.is_absolute():
                p_obj = WORKSPACE_DIR / p_obj
            parsed = json.loads(p_obj.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                plan_data = parsed
        except Exception:
            return {}, []
    if not isinstance(plan_data, dict):
        return {}, []
    raw_chunks = plan_data.get("chunks")
    chunks = [c for c in raw_chunks if isinstance(c, dict)] if isinstance(raw_chunks, list) else []
    return plan_data, chunks


def _build_plan_revision_wake_prompt(
    decision_id: str,
    plan_file: str,
    plan_dict: dict,
    step_changes: list[dict],
    extra_notes: str,
) -> str:
    """Build the [DECISION CARD EDIT LAUNCH] agent wake prompt for an edited FORGE build plan."""
    plan_title = str((plan_dict or {}).get("title") or "FORGE Build").strip()
    plan_ref = str(plan_file or "").strip() or "(inline plan payload)"
    origin_cid = str((plan_dict or {}).get("origin_channel_id") or "").strip()
    repo_str = str((plan_dict or {}).get("repo") or "").strip()

    lines: list[str] = [
        f"[DECISION CARD EDIT LAUNCH] Decision `{decision_id}` was edited and approved by Ryan.",
        f"Build Title: {plan_title}",
        f"Base Plan File: {plan_ref}",
    ]
    if repo_str:
        lines.append(f"Repo: {repo_str}")
    if origin_cid:
        lines.append(f"Origin Channel ID: {origin_cid}")

    lines.append("")
    lines.append("Requested Plain-English Step Changes:")
    if step_changes:
        for sc in step_changes:
            step_num = sc.get("step_number", "?")
            sc_title = str(sc.get("title") or "").strip()
            status = str(sc.get("status") or "unchanged").strip().lower()
            label = f"Step {step_num}" + (f" ({sc_title})" if sc_title else "")
            if status == "removed":
                lines.append(f"- {label}: REMOVED (drop this step from the revised plan)")
            elif status == "edited":
                updated_txt = str(sc.get("updated") or "").strip()
                lines.append(f"- {label}: EDITED -> {updated_txt[:600]}")
            else:
                lines.append(f"- {label}: UNCHANGED (keep as-is)")
    else:
        lines.append("- (No individual step diffs; apply the revision notes below.)")

    clean_notes = str(extra_notes or "").strip()
    if clean_notes:
        lines.append("")
        lines.append(f"Extra Notes / Additional Instructions:\n{clean_notes[:1200]}")

    lines.extend(
        [
            "",
            "Mandatory Next Actions (Direct Recompile & Launch — NO second approval gate):",
            f"1. Load `{plan_ref}` and apply all step edits, removals, and extra notes to `chunks`.",
            f"2. Set `\"approved_edit_of_decision_id\": \"{decision_id}\"` and `\"serialize_repo\": true` on the revised ForgePlan dict (and ensure `requires_approval` is not true).",
            "3. Validate the revised plan with `validate_forge_plan(plan)` from `tools/forge.py`.",
            "4. Enqueue and launch directly into #forge (`enqueue_build(plan, check_approval_gate=True)` or `python3 /workspace/tools/forge.py enqueue <revised_plan.json>`); the DB-verified edit bypass will launch immediately without re-staging an approval card.",
        ]
    )

    prompt = "\n".join(lines).strip()
    if len(prompt) > 3900:
        prompt = prompt[:3897].rstrip() + "..."
    return prompt


def _transition_decision_to_edited_approved(
    decision_id: str,
    *,
    receipt_text: str,
    payload_updater: Callable[[dict], dict],
    wake_prompt_builder: Callable[[sqlite3.Row, dict], str],
    db_path: Path | str,
) -> dict:
    """Atomically transition a pending Decision Card to edited_approved."""
    now = time.time()
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if not row:
            return {"ok": False, "not_found": True, "error": f"Decision `{decision_id}` not found."}
        try:
            payload_obj = json.loads(row["payload_json"] or "{}")
            if not isinstance(payload_obj, dict):
                payload_obj = {}
        except Exception:
            payload_obj = {}

        wake_prompt = wake_prompt_builder(row, dict(payload_obj))
        updated_payload = payload_updater(dict(payload_obj))

        cur = conn.execute(
            "UPDATE forge_decisions "
            "SET status = 'edited_approved', resolved_at = ?, receipt_text = ?, "
            "payload_json = ?, wake_prompt = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, receipt_text, json.dumps(updated_payload), wake_prompt[:4000], decision_id),
        )
        updated_row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
        if cur.rowcount == 0:
            cur_status = updated_row["status"] if updated_row else row["status"]
            return {
                "ok": False,
                "already_resolved": True,
                "status": cur_status,
                "error": f"Decision `{decision_id}` has already been resolved (status: `{cur_status}`).",
                "formatted_embed": render_decision_card_embed(updated_row) if updated_row else {},
                "formatted_card": format_decision_card_text(updated_row) if updated_row else "",
            }

        return {
            "ok": True,
            "decision_id": decision_id,
            "status": "edited_approved",
            "channel_id": int(updated_row["channel_id"]),
            "wake_prompt": wake_prompt,
            "formatted_embed": render_decision_card_embed(updated_row),
            "formatted_card": format_decision_card_text(updated_row),
        }


def _apply_plan_edit_decision_in_db(
    decision_id: str,
    step_changes: list[dict],
    extra_notes: str,
    wake_prompt: str,
    db_path: Path | str,
) -> dict:
    """Atomically transition a pending forge_enqueue Decision Card to edited_approved."""

    def _update_payload(payload_obj: dict) -> dict:
        payload_obj["edited_steps"] = step_changes
        if extra_notes:
            payload_obj["extra_notes"] = extra_notes
        return payload_obj

    return _transition_decision_to_edited_approved(
        decision_id,
        receipt_text="Recompiling edited plan & launching straight into #forge...",
        payload_updater=_update_payload,
        wake_prompt_builder=lambda _row, _payload: wake_prompt,
        db_path=db_path,
    )


async def _dispatch_modal_wake(
    on_wake_callback: Optional[Callable[[str, int, str], Awaitable[Any]]],
    wake_prompt: str,
    channel_id: Optional[int],
    db_res: dict,
    interaction: discord.Interaction,
    decision_id: str,
) -> None:
    """Invoke the optional async/sync wake callback targeting the decision card's channel."""
    target_channel_id = (
        int(channel_id)
        if channel_id is not None
        else int(db_res.get("channel_id") or getattr(interaction, "channel_id", None) or ZERO_CHAT_CHANNEL_ID)
    )
    if on_wake_callback is not None:
        cb_res = on_wake_callback(wake_prompt, target_channel_id, decision_id)
        if inspect.isawaitable(cb_res):
            await cb_res


class ForgePlanEditModal(discord.ui.Modal):
    """Plain-English Discord Modal for editing multi-step FORGE build Decision Cards."""

    def __init__(
        self,
        decision_id: str,
        current_payload: dict,
        *,
        db_path: Path | str = FORGE_DB_PATH,
        on_wake_callback: Optional[Callable[[str, int, str], Awaitable[Any]]] = None,
        channel_id: Optional[int] = None,
        title: str = "",
        summary: str = "",
    ):
        super().__init__(title="Edit Build Steps")
        self.decision_id = decision_id
        self.current_payload = dict(current_payload or {})
        self.db_path = db_path
        self.on_wake_callback = on_wake_callback
        self.channel_id = channel_id
        self.card_title = title
        self.card_summary = summary

        self.plan_file = str(
            self.current_payload.get("plan_file") or self.current_payload.get("plan_path") or ""
        ).strip()
        self.plan_dict, self.chunks = _load_plan_chunks_from_payload(self.current_payload)

        self._step_entries: list[tuple[int, str, str, discord.ui.TextInput]] = []
        self.step_inputs: list[discord.ui.TextInput] = []
        self._single_fallback_mode = False
        self._extra_default = ""

        if not self.chunks:
            self._single_fallback_mode = True
            self.extra_input = discord.ui.TextInput(
                label="Requested Changes (Plain English)",
                style=discord.TextStyle.paragraph,
                required=True,
                max_length=2000,
                placeholder="Describe what to change, add, or remove in this build...",
            )
            self.add_item(self.extra_input)
        else:
            for idx, chunk in enumerate(self.chunks[:4]):
                ch_title = str(chunk.get("title") or "").strip()
                label = _format_modal_label(f"Step {idx + 1}: ", ch_title, max_len=45)
                default_val = _summarize_chunk_for_edit_modal(chunk, max_len=900)
                ti = discord.ui.TextInput(
                    label=label,
                    style=discord.TextStyle.paragraph,
                    default=default_val,
                    required=False,
                    max_length=1500,
                    placeholder="Edit this step in plain English, or clear box to drop it",
                )
                self.add_item(ti)
                self.step_inputs.append(ti)
                self._step_entries.append((idx, ch_title, default_val, ti))

            if len(self.chunks) > 4:
                overflow_chunks = self.chunks[4:]
                per_chunk_budget = max(120, 3500 // len(overflow_chunks))
                overflow_lines = [
                    f"Step {4 + offset + 1}: {_summarize_chunk_for_edit_modal(ch, max_len=per_chunk_budget)}"
                    for offset, ch in enumerate(overflow_chunks)
                ]
                overflow_default = "\n\n".join(overflow_lines).strip()
                if len(overflow_default) > 3950:
                    overflow_default = overflow_default[:3947].rstrip() + "..."
                self._extra_default = overflow_default
                overflow_label = _format_modal_label(
                    f"Steps 5-{len(self.chunks)} & Extra Notes", "", max_len=45
                )
                self.extra_input = discord.ui.TextInput(
                    label=overflow_label,
                    style=discord.TextStyle.paragraph,
                    default=overflow_default,
                    required=False,
                    max_length=4000,
                    placeholder="Edit steps 5+ or add notes (clear box to drop steps 5+)",
                )
            else:
                self.extra_input = discord.ui.TextInput(
                    label="Extra Notes / Add Step (Optional)",
                    style=discord.TextStyle.paragraph,
                    default="",
                    required=False,
                    max_length=1500,
                    placeholder="Add extra requirements, constraints, or new steps...",
                )
            self.add_item(self.extra_input)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        step_changes: list[dict] = []
        for idx, ch_title, default_val, ti in self._step_entries:
            raw_val = (ti.value or "").strip()
            orig_val = (default_val or "").strip()
            if not raw_val:
                status = "removed"
            elif raw_val == orig_val:
                status = "unchanged"
            else:
                status = "edited"
            step_changes.append(
                {
                    "step_number": idx + 1,
                    "chunk_index": idx,
                    "title": ch_title,
                    "status": status,
                    "original": orig_val,
                    "updated": raw_val,
                }
            )

        extra_raw = (self.extra_input.value or "").strip()
        extra_default = (self._extra_default or "").strip()
        extra_notes = ""

        if self._single_fallback_mode:
            if not extra_raw:
                await interaction.followup.send(
                    "⚠️ Please describe your requested changes before submitting.",
                    ephemeral=True,
                )
                return
            extra_notes = extra_raw
        elif len(self.chunks) > 4:
            if not extra_raw:
                for idx in range(4, len(self.chunks)):
                    ch_title = str(self.chunks[idx].get("title") or "").strip()
                    step_changes.append(
                        {
                            "step_number": idx + 1,
                            "chunk_index": idx,
                            "title": ch_title,
                            "status": "removed",
                            "original": _summarize_chunk_for_edit_modal(self.chunks[idx], max_len=400),
                            "updated": "",
                        }
                    )
            elif extra_raw == extra_default:
                for idx in range(4, len(self.chunks)):
                    ch_title = str(self.chunks[idx].get("title") or "").strip()
                    step_changes.append(
                        {
                            "step_number": idx + 1,
                            "chunk_index": idx,
                            "title": ch_title,
                            "status": "unchanged",
                            "original": "",
                            "updated": "",
                        }
                    )
            else:
                step_changes.append(
                    {
                        "step_number": f"5-{len(self.chunks)}",
                        "chunk_index": 4,
                        "title": f"Steps 5-{len(self.chunks)}",
                        "status": "edited",
                        "original": extra_default,
                        "updated": extra_raw,
                    }
                )
                extra_notes = f"Steps 5-{len(self.chunks)} & Extra Notes:\n{extra_raw}"
        else:
            extra_notes = extra_raw

        if (
            not self._single_fallback_mode
            and step_changes
            and all(sc.get("status") == "removed" for sc in step_changes)
            and not extra_notes
        ):
            await interaction.followup.send(
                "⚠️ All build steps were cleared and no extra notes were provided. Use Dismiss to cancel this build, or keep at least one step or note.",
                ephemeral=True,
            )
            return

        wake_prompt = _build_plan_revision_wake_prompt(
            self.decision_id,
            self.plan_file,
            self.plan_dict,
            step_changes,
            extra_notes,
        )

        db_res = await asyncio.to_thread(
            _apply_plan_edit_decision_in_db,
            self.decision_id,
            step_changes,
            extra_notes,
            wake_prompt,
            self.db_path,
        )
        if not db_res.get("ok"):
            if db_res.get("already_resolved"):
                await _finalize_decision_card_message(interaction.message, db_res)
            else:
                await _disable_decision_card_buttons(interaction.message)
            await interaction.followup.send(
                f"⚠️ {db_res.get('error', 'Could not apply edited plan.')}",
                ephemeral=True,
            )
            return

        await _finalize_decision_card_message(interaction.message, db_res)
        await _dispatch_modal_wake(
            self.on_wake_callback,
            wake_prompt,
            self.channel_id,
            db_res,
            interaction,
            self.decision_id,
        )


_DATE_ONLY_MODAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_brief_edit_modal_time(raw_text: str, tz_name: str = "America/Los_Angeles") -> str:
    """Parse ISO-8601, date-only YYYY-MM-DD, or readable PT date/time into normalized ISO-8601 (or YYYY-MM-DD)."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("Timestamp must be a non-empty string.")
    text = raw_text.strip()
    tz = ZoneInfo(tz_name)

    if _DATE_ONLY_MODAL_RE.fullmatch(text):
        datetime.strptime(text, "%Y-%m-%d")
        return text

    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.isoformat()
    except ValueError:
        pass

    cleaned = re.sub(r"\s+", " ", text).strip()
    cleaned_ampm = re.sub(r"(?i)(?<=\d)(am|pm)$", r" \1", cleaned).upper()
    for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(cleaned_ampm, fmt).replace(tzinfo=tz)
            return dt.isoformat()
        except ValueError:
            continue

    raise ValueError(
        f"Invalid date/time {raw_text!r}. Use YYYY-MM-DD HH:MM, YYYY-MM-DD HH:MM AM/PM, YYYY-MM-DD, or ISO-8601."
    )


def _format_brief_modal_time_default(raw_value: Any, tz_name: str = "America/Los_Angeles") -> str:
    """Format stored ISO-8601 or date-only value cleanly for BRIEF Edit modal pre-fill."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        return ""
    text = raw_value.strip()
    if _DATE_ONLY_MODAL_RE.fullmatch(text):
        return text
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        tz = ZoneInfo(tz_name)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        else:
            dt = dt.astimezone(tz)
        return dt.strftime("%Y-%m-%d %H:%M:%S" if dt.second else "%Y-%m-%d %H:%M")
    except ValueError:
        return text


def _resolve_brief_modal_args(current_payload: dict) -> dict:
    """Return pre-filled BRIEF calendar args from payload['args'] or fall back to BriefGateStore."""
    if not isinstance(current_payload, dict):
        return {}
    direct_args = current_payload.get("args")
    if isinstance(direct_args, dict) and direct_args:
        return dict(direct_args)

    proposal_id = str(current_payload.get("proposal_id") or "").strip()
    state_dir = current_payload.get("state_dir")
    if proposal_id and state_dir:
        gate_db_path = Path(str(state_dir)) / "gate.db"
        if gate_db_path.is_file():
            try:
                from tools.brief.gate import BriefGateStore

                row = BriefGateStore(gate_db_path).get_proposal(proposal_id)
                if row and row.get("args_json"):
                    parsed = json.loads(str(row["args_json"]))
                    if isinstance(parsed, dict):
                        return parsed
            except Exception:
                pass
    return dict(direct_args) if isinstance(direct_args, dict) else {}


def _build_disabled_decision_card_view(
    message: Optional[discord.Message],
    *,
    decision_id: str = "",
    handler_type: str = "",
    approve_label: Optional[str] = None,
) -> discord.ui.View:
    """Build a disabled Discord View for a Decision Card, preserving or applying the primary label."""
    view = discord.ui.View.from_message(message) if message else discord.ui.View()
    if view.children:
        approve_cid = f"forge_approve:{decision_id}" if decision_id else ""
        resolved_label = (str(approve_label).strip() if approve_label is not None else "")[:80]
        for item in view.children:
            item.disabled = True
            if resolved_label and approve_cid and getattr(item, "custom_id", None) == approve_cid:
                item.label = resolved_label
        return view

    if decision_id:
        rows = _build_decision_card_components(
            decision_id,
            handler_type,
            disabled=True,
            approve_label=approve_label,
        )
        style_map = {
            1: discord.ButtonStyle.primary,
            2: discord.ButtonStyle.secondary,
            3: discord.ButtonStyle.success,
            4: discord.ButtonStyle.danger,
        }
        for row in rows:
            for comp in row.get("components", []):
                view.add_item(
                    discord.ui.Button(
                        style=style_map.get(comp.get("style"), discord.ButtonStyle.secondary),
                        label=comp.get("label", "Approve"),
                        custom_id=comp.get("custom_id"),
                        disabled=True,
                    )
                )
    return view


async def _disable_decision_card_buttons(
    message: Optional[discord.Message],
    *,
    decision_id: str = "",
    handler_type: str = "",
    approve_label: Optional[str] = None,
) -> None:
    if not message:
        return
    try:
        view = _build_disabled_decision_card_view(
            message,
            decision_id=decision_id,
            handler_type=handler_type,
            approve_label=approve_label,
        )
        await message.edit(view=view)
    except Exception:
        pass


async def _finalize_decision_card_message(
    message: Optional[discord.Message],
    res: dict,
    *,
    decision_id: str = "",
    handler_type: str = "",
    approve_label: Optional[str] = None,
) -> None:
    if not message:
        return
    try:
        view = _build_disabled_decision_card_view(
            message,
            decision_id=decision_id,
            handler_type=handler_type,
            approve_label=approve_label,
        )
        if res.get("formatted_embed"):
            embed = discord.Embed.from_dict(res["formatted_embed"])
            await message.edit(content="", embed=embed, view=view)
        elif res.get("formatted_card"):
            await message.edit(content=res["formatted_card"], view=view)
        else:
            await message.edit(view=view)
    except Exception:
        pass


class BriefProposalEditModal(discord.ui.Modal):
    """Native Discord Modal for editing BRIEF calendar proposal fields before execution."""

    def __init__(self, decision_id: str, current_payload: dict, db_path: Path | str = FORGE_DB_PATH):
        super().__init__(title="Edit BRIEF Event")
        self.decision_id = decision_id
        self.db_path = db_path
        self._current_payload = dict(current_payload or {})
        self._action = str(self._current_payload.get("action") or "calendar.create").strip()
        self._base_args = _resolve_brief_modal_args(self._current_payload)

        summary_default = str(self._base_args.get("summary") or "")[:300]
        start_default = _format_brief_modal_time_default(self._base_args.get("start"))[:100]
        end_default = _format_brief_modal_time_default(self._base_args.get("end"))[:100]
        location_default = str(self._base_args.get("location") or "")[:300]
        desc_default = str(self._base_args.get("description") or "")[:2000]
        is_update = self._action == "calendar.update"

        self.summary_input = discord.ui.TextInput(
            label="Title",
            style=discord.TextStyle.short,
            default=summary_default,
            required=(not is_update or bool(summary_default)),
        )
        self.start_input = discord.ui.TextInput(
            label="Start (PT, YYYY-MM-DD HH:MM or ISO)",
            style=discord.TextStyle.short,
            default=start_default,
            required=(not is_update or bool(start_default)),
        )
        self.end_input = discord.ui.TextInput(
            label="End (PT, YYYY-MM-DD HH:MM or ISO)",
            style=discord.TextStyle.short,
            default=end_default,
            required=(not is_update or bool(end_default)),
        )
        self.location_input = discord.ui.TextInput(
            label="Location",
            style=discord.TextStyle.short,
            default=location_default,
            required=False,
        )
        self.description_input = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            default=desc_default,
            required=False,
        )
        for field in (
            self.summary_input,
            self.start_input,
            self.end_input,
            self.location_input,
            self.description_input,
        ):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        merged_args = dict(self._base_args)
        try:
            summary_val = (self.summary_input.value or "").strip()
            if summary_val:
                merged_args["summary"] = summary_val
            elif self._action != "calendar.update" or "summary" in merged_args:
                raise ValueError("Title cannot be empty.")

            start_raw = (self.start_input.value or "").strip()
            if start_raw:
                merged_args["start"] = _parse_brief_edit_modal_time(start_raw)
            elif self._action != "calendar.update" or "start" in merged_args:
                raise ValueError("Start time cannot be empty.")

            end_raw = (self.end_input.value or "").strip()
            if end_raw:
                merged_args["end"] = _parse_brief_edit_modal_time(end_raw)
            elif self._action != "calendar.update" or "end" in merged_args:
                raise ValueError("End time cannot be empty.")

            loc_val = (self.location_input.value or "").strip()
            if loc_val:
                merged_args["location"] = loc_val
            elif "location" in merged_args:
                if self._action == "calendar.update":
                    merged_args["location"] = ""
                else:
                    merged_args.pop("location", None)

            desc_val = (self.description_input.value or "").strip()
            if desc_val:
                merged_args["description"] = desc_val
            elif "description" in merged_args:
                if self._action == "calendar.update":
                    merged_args["description"] = ""
                else:
                    merged_args.pop("description", None)

            if self._action in ("calendar.create", "calendar.update"):
                from tools.brief.actions import validate_action_args

                merged_args = validate_action_args(self._action, merged_args)
        except Exception as e:
            await interaction.followup.send(f"⚠️ Invalid BRIEF event fields: `{e}`", ephemeral=True)
            return

        await _disable_decision_card_buttons(interaction.message)
        res = await asyncio.to_thread(
            execute_decision,
            self.decision_id,
            user_id=interaction.user.id,
            override_payload={"args": merged_args},
            db_path=self.db_path,
        )
        await _finalize_decision_card_message(interaction.message, res)
        if not res.get("ok"):
            await interaction.followup.send(
                f"⚠️ Could not execute edited BRIEF proposal: {res.get('error', 'unknown error')}",
                ephemeral=True,
            )


def _brief_edit_modal_placeholder(action: str) -> str:
    """Return action-aware plain-English placeholder text (<= 100 chars) for BRIEF Edit modal."""
    act = str(action or "").strip().lower()
    if act in ("gmail.archive_threads", "gmail.archive_thread"):
        return "e.g. Skip the school email and archive the rest"
    if act == "gmail.create_draft":
        return "e.g. Make the tone warmer and mention Friday at 2 PM"
    if act in ("calendar.create", "calendar.update"):
        return "e.g. Move to 3 PM PT, shorten to 30 min, or add Zoom link"
    return "e.g. Skip the school email and archive the rest, or move to 3 PM PT"


def _build_brief_proposal_revision_prompt(
    decision_id: str,
    *,
    proposal_id: str,
    action: str,
    current_args: Mapping[str, Any] | None,
    requested_changes: str,
    title: str = "",
    summary: str = "",
    state_dir: str = "",
) -> str:
    """Build the owner-initiated revision prompt/event body for BRIEF to supersede a proposal."""
    clean_proposal_id = str(proposal_id or "").strip() or "(unknown)"
    clean_action = str(action or "").strip() or "(unknown)"
    clean_changes = str(requested_changes or "").strip()
    clean_title = str(title or "").strip()
    clean_summary = str(summary or "").strip()
    clean_state_dir = str(state_dir or "").strip()

    try:
        serialized_args = json.dumps(
            dict(current_args) if isinstance(current_args, Mapping) else {},
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    except Exception:
        serialized_args = str(current_args or {})

    header_lines = [
        "Author: Ryan (via BRIEF Proposal Edit modal)",
        "",
        f"[BRIEF PROPOSAL REVISION REQUEST] Decision `{decision_id}` was edited by Ryan.",
        f"proposal_id: {clean_proposal_id}",
        f"action: {clean_action}",
    ]
    if clean_title:
        header_lines.append(f"card_title: {clean_title[:200]}")
    if clean_summary:
        header_lines.append(f"card_summary: {clean_summary[:400]}")
    if clean_state_dir:
        header_lines.append(f"state_dir: {clean_state_dir}")

    state_flag = f" --state-dir {shlex.quote(clean_state_dir)}" if clean_state_dir else ""
    sup_flag = (
        f" --supersedes {shlex.quote(clean_proposal_id)}"
        if clean_proposal_id != "(unknown)"
        else ""
    )
    footer_lines = [
        "",
        f"Requested Changes (Plain English):\n{clean_changes[:1500]}",
        "",
        "Mandatory Instructions for BRIEF:",
        "1. Apply Ryan's requested changes to the staged proposal arguments above.",
        (
            "2. Write a replacement proposal using `supersedes_proposal_id` "
            f"(`{clean_proposal_id}`) via `python3 -m tools.brief.cli propose "
            f"--action {clean_action} --args-json '<revised_json>' "
            f"--reason '<concise rationale>' --from-session 'intake/discord/brief'"
            f"{sup_flag}{state_flag}` so the BRIEF Approval Gate posts the updated Decision Card."
        ),
        "3. Keep all Gmail and Calendar writes strictly inside the BRIEF Approval Gate (do NOT execute directly).",
    ]

    overhead = sum(len(line) + 1 for line in header_lines + footer_lines) + 28
    args_budget = max(200, min(2200, 3900 - overhead))
    if len(serialized_args) > args_budget:
        serialized_args = serialized_args[: args_budget - 3].rstrip() + "..."

    lines = [
        *header_lines,
        "",
        f"Current Args:\n```json\n{serialized_args}\n```",
        *footer_lines,
    ]
    prompt = "\n".join(lines).strip()
    if len(prompt) > 3900:
        prompt = prompt[:3897].rstrip() + "..."
    return prompt


def _apply_brief_proposal_revision_in_db(
    decision_id: str,
    *,
    requested_changes: str,
    title: str,
    summary: str,
    current_payload: dict,
    resolved_args: dict,
    db_path: Path | str,
) -> dict:
    """Atomically transition a pending brief_proposal Decision Card to edited_approved."""
    meta: dict[str, Any] = {}

    def _effective_payload(payload_obj: dict) -> dict:
        merged = dict(payload_obj or {})
        if isinstance(current_payload, dict):
            for k, v in current_payload.items():
                if k not in merged or merged[k] in (None, "", {}):
                    merged[k] = v
        return merged

    def _build_wake(row: sqlite3.Row, payload_obj: dict) -> str:
        eff_payload = _effective_payload(payload_obj)
        proposal_id = str(eff_payload.get("proposal_id") or "").strip()
        action = str(eff_payload.get("action") or "").strip()
        args = resolved_args or _resolve_brief_modal_args(eff_payload)
        meta["proposal_id"] = proposal_id
        meta["action"] = action
        meta["payload"] = eff_payload
        return _build_brief_proposal_revision_prompt(
            decision_id,
            proposal_id=proposal_id,
            action=action,
            current_args=args,
            requested_changes=requested_changes,
            title=title or str(row["title"] or "").strip(),
            summary=summary or str(row["summary"] or "").strip(),
            state_dir=str(eff_payload.get("state_dir") or "").strip(),
        )

    def _update_payload(payload_obj: dict) -> dict:
        payload_obj["requested_changes"] = requested_changes
        return payload_obj

    res = _transition_decision_to_edited_approved(
        decision_id,
        receipt_text="Revision requested — BRIEF is updating this proposal...",
        payload_updater=_update_payload,
        wake_prompt_builder=_build_wake,
        db_path=db_path,
    )
    if res.get("ok"):
        res.update(meta)
    return res


def _enqueue_brief_proposal_revision_event(
    payload: Mapping[str, Any] | None,
    *,
    decision_id: str,
    proposal_id: str,
    action: str,
    revision_body: str,
) -> int | None:
    """Enqueue an owner-initiated revision request into BRIEF's BriefQueue."""
    payload_dict = dict(payload) if isinstance(payload, Mapping) else {}
    raw_state_dir = str(payload_dict.get("state_dir") or "").strip()
    raw_memory_dir = str(payload_dict.get("memory_dir") or "").strip()
    raw_config_path = str(payload_dict.get("config_path") or "").strip()

    if not raw_state_dir and not raw_config_path:
        raise ValueError("Missing state_dir/config_path in brief_proposal payload.")

    state_dir: Optional[Path] = Path(raw_state_dir) if raw_state_dir else None
    memory_dir: Optional[Path] = Path(raw_memory_dir) if raw_memory_dir else None
    cfg_path: Optional[Path] = None
    if raw_config_path:
        cand = Path(raw_config_path)
        if cand.is_file():
            cfg_path = cand
        elif state_dir is None:
            raise FileNotFoundError(f"BRIEF config file not found: {cand}")

    from tools.brief.config import BriefConfig
    from tools.brief.queue import BriefQueue

    cfg = BriefConfig.load(
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
    )
    allowlisted = list(cfg.allowlisted_emails or []) or ["owner@localhost"]
    queue = BriefQueue(cfg.db_path, allowlisted_senders=allowlisted)
    queue.init_db()
    sender = cfg.allowlisted_emails[0] if cfg.allowlisted_emails else "owner@localhost"
    ext_prop = str(proposal_id or "").strip() or "none"
    external_id = (
        f"brief_edit:{decision_id}:{ext_prop}:{int(time.time() * 1000)}:{secrets.token_hex(3)}"
    )
    return queue.enqueue_event(
        source="discord",
        key="brief",
        target_tag="intake/discord/brief",
        external_id=external_id,
        sender=sender,
        body=revision_body,
        received_at=time.time(),
    )


class BriefProposalPlainEnglishEditModal(discord.ui.Modal):
    """Plain-English Discord Modal that wakes BRIEF to revise a staged proposal."""

    def __init__(
        self,
        decision_id: str,
        current_payload: dict,
        *,
        db_path: Path | str = FORGE_DB_PATH,
        on_wake_callback: Optional[Callable[[str, int, str], Awaitable[Any]]] = None,
        channel_id: Optional[int] = None,
        title: str = "",
        summary: str = "",
    ):
        super().__init__(title="Edit BRIEF Proposal")
        self.decision_id = decision_id
        self.current_payload = dict(current_payload or {})
        self.db_path = db_path
        self.on_wake_callback = on_wake_callback
        self.channel_id = channel_id
        self.card_title = str(title or "").strip()
        self.card_summary = str(summary or "").strip()
        self._action = str(self.current_payload.get("action") or "").strip()
        self._proposal_id = str(self.current_payload.get("proposal_id") or "").strip()
        self._base_args = _resolve_brief_modal_args(self.current_payload)
        approve_payload = (
            {**self.current_payload, "args": self._base_args}
            if self._base_args
            else self.current_payload
        )
        self._approve_label = _resolve_decision_approve_label("brief_proposal", approve_payload)

        self.changes_input = discord.ui.TextInput(
            label="What would you like to change?",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
            placeholder=_brief_edit_modal_placeholder(self._action),
        )
        self.add_item(self.changes_input)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        requested_changes = (self.changes_input.value or "").strip()
        if not requested_changes:
            await interaction.followup.send(
                "⚠️ Please describe what you would like to change before submitting.",
                ephemeral=True,
            )
            return

        await _disable_decision_card_buttons(
            interaction.message,
            decision_id=self.decision_id,
            handler_type="brief_proposal",
            approve_label=self._approve_label,
        )

        db_res = await asyncio.to_thread(
            _apply_brief_proposal_revision_in_db,
            self.decision_id,
            requested_changes=requested_changes,
            title=self.card_title,
            summary=self.card_summary,
            current_payload=self.current_payload,
            resolved_args=self._base_args,
            db_path=self.db_path,
        )
        if not db_res.get("ok"):
            if db_res.get("already_resolved"):
                await _finalize_decision_card_message(
                    interaction.message,
                    db_res,
                    decision_id=self.decision_id,
                    handler_type="brief_proposal",
                    approve_label=self._approve_label,
                )
            await interaction.followup.send(
                f"⚠️ {db_res.get('error', 'Could not apply requested changes.')}",
                ephemeral=True,
            )
            return

        enqueued = False
        try:
            enq_id = await asyncio.to_thread(
                _enqueue_brief_proposal_revision_event,
                db_res.get("payload") or self.current_payload,
                decision_id=self.decision_id,
                proposal_id=db_res.get("proposal_id") or self._proposal_id,
                action=db_res.get("action") or self._action,
                revision_body=db_res["wake_prompt"],
            )
            enqueued = enq_id is not None
        except Exception as exc:
            print(
                f"[FORGE] Warning: BriefQueue enqueue failed for revised proposal {self.decision_id}: {exc}"
            )
            enqueued = False

        if not enqueued:
            await _dispatch_modal_wake(
                self.on_wake_callback,
                db_res["wake_prompt"],
                self.channel_id,
                db_res,
                interaction,
                self.decision_id,
            )

        await _finalize_decision_card_message(
            interaction.message,
            db_res,
            decision_id=self.decision_id,
            handler_type="brief_proposal",
            approve_label=self._approve_label,
        )


class BriefProposalDismissModal(discord.ui.Modal):
    """Native Discord Modal capturing optional dismissal feedback to teach BRIEF."""

    def __init__(self, decision_id: str, db_path: Path | str = FORGE_DB_PATH):
        super().__init__(title="Dismiss BRIEF Proposal")
        self.decision_id = decision_id
        self.db_path = db_path
        self.reason_input = discord.ui.TextInput(
            label="Why? (Optional - teaches BRIEF)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=300,
            placeholder="e.g. No meetings before 9 AM, or skip school reminders",
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may dismiss FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        await _disable_decision_card_buttons(interaction.message)
        note_val = (self.reason_input.value or "").strip()
        res = await asyncio.to_thread(
            dismiss_decision,
            self.decision_id,
            user_id=interaction.user.id,
            note=note_val,
            db_path=self.db_path,
        )
        await _finalize_decision_card_message(interaction.message, res)
        if not res.get("ok"):
            await interaction.followup.send(
                f"⚠️ Could not dismiss BRIEF proposal: {res.get('error', 'unknown error')}",
                ephemeral=True,
            )


def _format_email_address_default(value: Any, max_len: int = 300) -> str:
    """Normalize an email address field (str or list[str]) for Discord TextInput pre-fill."""
    if isinstance(value, (list, tuple)):
        joined = ", ".join(str(v).strip() for v in value if str(v).strip())
    else:
        joined = str(value or "").strip()
    return joined[:max_len]


class SendMailEditModal(discord.ui.Modal):
    """Plain-English Discord Modal for editing outbound email Decision Cards before sending."""

    def __init__(self, decision_id: str, current_payload: dict, db_path: Path | str = FORGE_DB_PATH):
        super().__init__(title="Edit Outbound Email")
        self.decision_id = decision_id
        self.db_path = db_path
        self._current_payload = dict(current_payload or {})

        to_default = _format_email_address_default(self._current_payload.get("to"), max_len=300)
        cc_default = _format_email_address_default(self._current_payload.get("cc"), max_len=300)
        subject_default = str(self._current_payload.get("subject") or "").strip()[:300]
        raw_body = self._current_payload.get("body")
        if raw_body is None:
            raw_body = self._current_payload.get("text")
        body_default = str(raw_body or "")[:4000]

        self.to_input = discord.ui.TextInput(
            label="To",
            style=discord.TextStyle.short,
            default=to_default,
            required=True,
            max_length=300,
        )
        self.cc_input = discord.ui.TextInput(
            label="CC (Optional)",
            style=discord.TextStyle.short,
            default=cc_default,
            required=False,
            max_length=300,
        )
        self.subject_input = discord.ui.TextInput(
            label="Subject",
            style=discord.TextStyle.short,
            default=subject_default,
            required=True,
            max_length=300,
        )
        self.body_input = discord.ui.TextInput(
            label="Body",
            style=discord.TextStyle.paragraph,
            default=body_default,
            required=True,
            max_length=4000,
        )
        for field in (self.to_input, self.cc_input, self.subject_input, self.body_input):
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        to_val = (self.to_input.value or "").strip()
        cc_val = (self.cc_input.value or "").strip()
        subject_val = (self.subject_input.value or "").strip()
        body_val = (self.body_input.value or "").strip()

        if not to_val or not subject_val or not body_val:
            await interaction.followup.send(
                "⚠️ To, Subject, and Body are required before sending.",
                ephemeral=True,
            )
            return

        override_payload = dict(self._current_payload)
        override_payload["to"] = to_val
        if cc_val:
            override_payload["cc"] = cc_val
        else:
            override_payload.pop("cc", None)
        override_payload["subject"] = subject_val
        override_payload["body"] = body_val
        if "text" in override_payload:
            override_payload["text"] = body_val

        await _disable_decision_card_buttons(interaction.message)
        res = await asyncio.to_thread(
            execute_decision,
            self.decision_id,
            user_id=interaction.user.id,
            override_payload=override_payload,
            db_path=self.db_path,
        )
        await _finalize_decision_card_message(interaction.message, res)
        if not res.get("ok"):
            await interaction.followup.send(
                f"⚠️ Could not send edited email: {res.get('error', 'unknown error')}",
                ephemeral=True,
            )


def _build_general_revision_wake_prompt(
    decision_id: str,
    *,
    title: str,
    summary: str,
    handler_type: str,
    current_payload: dict,
    requested_changes: str,
) -> str:
    """Build the [DECISION CARD EDIT LAUNCH] wake prompt for general non-plan Decision Cards."""
    clean_title = str(title or "").strip() or "Staged Action"
    clean_summary = str(summary or "").strip()
    clean_handler = str(handler_type or "").strip() or "unknown"
    clean_changes = str(requested_changes or "").strip()

    try:
        serialized_payload = json.dumps(current_payload or {}, indent=2, default=str)
    except Exception:
        serialized_payload = str(current_payload or {})

    header_lines = [
        f"[DECISION CARD EDIT LAUNCH] Decision `{decision_id}` was edited and approved by Ryan.",
        f"Card Title: {clean_title}",
        f"Handler Type: {clean_handler}",
    ]
    if clean_summary:
        header_lines.append(f"Original Summary: {clean_summary[:600]}")

    footer_lines = [
        "",
        f"Requested Changes (Plain English):\n{clean_changes[:2000]}",
        "",
        "Mandatory Next Actions (Direct Validation & Execution — NO second approval gate):",
        "1. Apply Ryan's plain-English requested changes to the staged action parameters above.",
        "2. Validate the revised command, file edits, or parameters for safety and correctness.",
        "3. Execute the revised action directly right now and report the result cleanly (do NOT stage a second Decision Card for this edit).",
    ]

    overhead = sum(len(line) + 1 for line in header_lines + footer_lines) + 32
    payload_budget = max(250, min(3000, 3900 - overhead))
    if len(serialized_payload) > payload_budget:
        serialized_payload = serialized_payload[: payload_budget - 3].rstrip() + "..."

    lines = [
        *header_lines,
        "",
        f"Original Payload:\n```json\n{serialized_payload}\n```",
        *footer_lines,
    ]
    prompt = "\n".join(lines).strip()
    if len(prompt) > 3900:
        prompt = prompt[:3897].rstrip() + "..."
    return prompt


def _apply_general_edit_decision_in_db(
    decision_id: str,
    *,
    requested_changes: str,
    title: str,
    summary: str,
    handler_type: str,
    current_payload: dict,
    db_path: Path | str,
) -> dict:
    """Atomically transition a pending general Decision Card to edited_approved."""

    def _build_wake(row: sqlite3.Row, payload_obj: dict) -> str:
        return _build_general_revision_wake_prompt(
            decision_id,
            title=title or str(row["title"] or "").strip(),
            summary=summary or str(row["summary"] or "").strip(),
            handler_type=handler_type or str(row["handler_type"] or "").strip(),
            current_payload=current_payload or payload_obj,
            requested_changes=requested_changes,
        )

    def _update_payload(payload_obj: dict) -> dict:
        payload_obj["requested_changes"] = requested_changes
        return payload_obj

    return _transition_decision_to_edited_approved(
        decision_id,
        receipt_text="Applying plain-English edits & executing...",
        payload_updater=_update_payload,
        wake_prompt_builder=_build_wake,
        db_path=db_path,
    )


class PlainEnglishRevisionModal(discord.ui.Modal):
    """Plain-English Discord Modal for revising general non-plan Decision Cards."""

    def __init__(
        self,
        decision_id: str,
        current_payload: dict,
        *,
        handler_type: str = "",
        db_path: Path | str = FORGE_DB_PATH,
        on_wake_callback: Optional[Callable[[str, int, str], Awaitable[Any]]] = None,
        channel_id: Optional[int] = None,
        title: str = "",
        summary: str = "",
    ):
        super().__init__(title="Revise Staged Action")
        self.decision_id = decision_id
        self.current_payload = dict(current_payload or {})
        self.handler_type = str(handler_type or "").strip()
        self.db_path = db_path
        self.on_wake_callback = on_wake_callback
        self.channel_id = channel_id
        self.card_title = str(title or "").strip()
        self.card_summary = str(summary or "").strip()

        self.changes_input = discord.ui.TextInput(
            label="Requested Changes (Plain English)",
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
            placeholder="Describe what to change before running this action",
        )
        self.add_item(self.changes_input)

    async def on_submit(self, interaction: discord.Interaction):
        if int(interaction.user.id) != OWNER_USER_ID:
            await interaction.response.send_message(
                "⛔ Only the system owner may edit and approve FORGE Decision Cards.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()

        requested_changes = (self.changes_input.value or "").strip()
        if not requested_changes:
            await interaction.followup.send(
                "⚠️ Please describe your requested changes before submitting.",
                ephemeral=True,
            )
            return

        db_res = await asyncio.to_thread(
            _apply_general_edit_decision_in_db,
            self.decision_id,
            requested_changes=requested_changes,
            title=self.card_title,
            summary=self.card_summary,
            handler_type=self.handler_type,
            current_payload=self.current_payload,
            db_path=self.db_path,
        )
        if not db_res.get("ok"):
            if db_res.get("already_resolved"):
                await _finalize_decision_card_message(interaction.message, db_res)
            else:
                await _disable_decision_card_buttons(interaction.message)
            await interaction.followup.send(
                f"⚠️ {db_res.get('error', 'Could not apply requested changes.')}",
                ephemeral=True,
            )
            return

        await _finalize_decision_card_message(interaction.message, db_res)
        await _dispatch_modal_wake(
            self.on_wake_callback,
            db_res["wake_prompt"],
            self.channel_id,
            db_res,
            interaction,
            self.decision_id,
        )


def build_decision_edit_modal(
    decision_id: str,
    handler_type: str,
    current_payload: dict,
    *,
    db_path: Path | str = FORGE_DB_PATH,
    on_wake_callback: Optional[Callable[[str, int, str], Awaitable[Any]]] = None,
    channel_id: Optional[int] = None,
    title: str = "",
    summary: str = "",
) -> discord.ui.Modal:
    """Route a Decision Card Edit click to the appropriate plain-English Discord Modal."""
    normalized_handler = str(handler_type or "").strip().lower()
    if normalized_handler == "brief_proposal":
        return BriefProposalPlainEnglishEditModal(
            decision_id,
            current_payload,
            db_path=db_path,
            on_wake_callback=on_wake_callback,
            channel_id=channel_id,
            title=title,
            summary=summary,
        )
    if normalized_handler == "forge_enqueue":
        return ForgePlanEditModal(
            decision_id,
            current_payload,
            db_path=db_path,
            on_wake_callback=on_wake_callback,
            channel_id=channel_id,
            title=title,
            summary=summary,
        )
    if normalized_handler == "send_mail":
        return SendMailEditModal(decision_id, current_payload, db_path=db_path)
    return PlainEnglishRevisionModal(
        decision_id,
        current_payload,
        handler_type=normalized_handler,
        db_path=db_path,
        on_wake_callback=on_wake_callback,
        channel_id=channel_id,
        title=title,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# 6. Global `/queue` Digest & Active Build Inspection
# ---------------------------------------------------------------------------

def has_active_forge_builds(db_path: Path | str = FORGE_DB_PATH) -> list[str]:
    """Return list of active build IDs currently queued or running in FORGE."""
    try:
        with get_db_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT id, title FROM forge_builds WHERE status IN ('queued', 'running')"
            ).fetchall()
            return [f"{r['id']} ({r['title']})" for r in rows]
    except Exception:
        return []


def format_queue_digest(
    request_channel_id: Optional[int] = None,
    db_path: Path | str = FORGE_DB_PATH,
) -> str:
    """Render the unified /queue summary covering #forge builds, background jobs, and pending decisions."""
    try:
        req_ch_id = int(request_channel_id) if request_channel_id is not None else None
    except (TypeError, ValueError):
        req_ch_id = None
    is_private_channel = req_ch_id == ZERO_CHAT_CHANNEL_ID
    is_vault_channel = req_ch_id == VAULT_CHANNEL_ID
    expire_stale_decisions(db_path=db_path)

    builds = _query_unified_rows(
        "SELECT * FROM forge_builds WHERE status IN ('queued', 'running', 'awaiting_approval')",
        db_path=db_path,
        sort_key="created_at",
        reverse=True,
        limit=10,
    )
    recent_builds = _query_unified_rows(
        "SELECT * FROM forge_builds WHERE status IN ('completed', 'failed')",
        db_path=db_path,
        sort_key="updated_at",
        reverse=True,
        limit=3,
    )
    jobs = _query_unified_rows(
        "SELECT * FROM forge_jobs WHERE status IN ('starting', 'running')",
        db_path=db_path,
        sort_key="start_time",
        reverse=True,
    )
    if not is_vault_channel:
        jobs = [j for j in jobs if not _is_vault_job(j)]
    jobs = jobs[:10]
    if is_private_channel:
        decisions = _query_unified_rows(
            "SELECT * FROM forge_decisions WHERE status = 'pending'",
            db_path=db_path,
            sort_key="created_at",
            reverse=False,
        )
    else:
        decisions = _query_unified_rows(
            "SELECT * FROM forge_decisions WHERE status = 'pending' AND is_private = 0",
            db_path=db_path,
            sort_key="created_at",
            reverse=False,
        )

    lines = [f"### 🛠️ FORGE Queue & Decisions Rollup (<#{FORGE_CHANNEL_ID}>)"]

    # 1. Active Builds
    lines.append("\n**Active FORGE Builds:**")
    if not builds:
        lines.append("- *No active multi-chunk builds in queue.*")
    else:
        for b in builds:
            lines.append(f"- 🔨 **`{b['id']}` — {b['title']}** (`{b['status'].upper()}` | Origin: <#{b['origin_thread_id'] or b['origin_channel_id']}>)")

    # 2. Active Background Jobs
    lines.append("\n**Active Background Tasks:**")
    if not jobs:
        lines.append("- *No detached background tasks currently running.*")
    else:
        for j in jobs:
            elapsed = int(time.time() - float(j["start_time"]))
            job_title = _humanize_job_name(j["name"]) or "Background Task"
            lines.append(f"- ⚙️ **`{j['id']}` — {job_title}** (`{j['status']}`, {elapsed}s elapsed)")

    # 3. Pending Decision Cards
    lines.append("\n**Pending Action Approvals (Decisions):**")
    if not decisions:
        lines.append("- *Zero pending approval cards.*")
    else:
        for d in decisions:
            lines.append(
                f"- 🛡️ **`{d['id']}` [{d['category'].upper()}] {d['title']}** in <#{d['channel_id']}> — {d['summary'][:100]}"
            )

    # 4. Recent Completed Builds
    if recent_builds:
        lines.append("\n**Recent Completed Builds:**")
        for rb in recent_builds:
            icon = "✅" if rb["status"] == "completed" else "❌"
            lines.append(f"- {icon} `{rb['id']}`: {rb['title']} ({_now_pt_str(rb['updated_at'])})")

    return "\n".join(lines)


def _short_pt_str(ts: Optional[float] = None) -> str:
    """Return a compact Pacific Time timestamp like 'Nov 26, 12:55 AM PT'."""
    dt = datetime.fromtimestamp(ts, tz=PT_TZ) if ts is not None else datetime.now(PT_TZ)
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{dt.strftime('%b')} {dt.day}, {hour}:{dt.minute:02d} {ampm} PT"


def _truncate_label(text: str, max_len: int = 56) -> str:
    """Truncate a label cleanly at a word boundary without ugly mid-word or dangling-conjunction cuts."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= max_len:
        return clean
    clipped = clean[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-(&/")
    dangling = {"&", "and", "or", "in", "to", "for", "of", "with", "the", "a", "an", "on", "at", "by"}
    words = clipped.split()
    while len(words) > 2 and words[-1].lower().rstrip(",;:-") in dangling:
        words.pop()
    clipped = " ".join(words).rstrip(" ,;:-(&/")
    return f"{clipped or clean[: max_len - 1]}…"


def _format_header_decision_line(d: dict[str, Any]) -> str:
    """Render a compact, scannable single-line pending approval item for the #forge pinned board."""
    ch_ref = f"<#{d['channel_id']}>"
    cat = str(d.get("category") or "").strip().lower()
    handler = str(d.get("handler_type") or "").strip().lower()

    if cat == "bridge_reload" or handler == "bridge_reload":
        reason_title = ""
        try:
            payload = json.loads(d.get("payload_json") or "{}")
            raw_reason = str(payload.get("reason") or "")
            m = re.search(r"FORGE build\s+\S+\s*\((.+)\)", raw_reason)
            if m:
                reason_title = m.group(1).strip()
        except Exception:
            pass
        if not reason_title:
            raw_sum = str(d.get("summary") or "")
            m2 = re.search(r"Build\s+`?fg-[^`\s]+`?\s*\(([^)]+)\)", raw_sum)
            if m2:
                reason_title = m2.group(1).strip()
        if reason_title:
            return f"- 🔄 Reload Bridge: {_truncate_label(reason_title, 48)} ({ch_ref})"
        return f"- 🔄 Reload Bridge ({ch_ref})"

    raw_title = str(d.get("title") or "").strip()
    clean_title = re.sub(r"\s*\((?:fg|dec|dt)-[A-Za-z0-9_-]+\)", "", raw_title).strip()
    clean_title = re.sub(r"^\[?[A-Z_]+\]?\s*", "", clean_title).strip() or raw_title
    return f"- 🛡️ {_truncate_label(clean_title, 56)} ({ch_ref})"


def format_forge_channel_header(db_path: Path | str = FORGE_DB_PATH) -> str:
    """Render the live #forge pinned status board in a compact, scannable layout."""
    builds = _query_unified_rows(
        "SELECT * FROM forge_builds WHERE status IN ('queued', 'running', 'awaiting_approval')",
        db_path=db_path,
        sort_key="created_at",
        reverse=True,
        limit=10,
    )
    jobs = _query_unified_rows(
        "SELECT * FROM forge_jobs WHERE status IN ('starting', 'running')",
        db_path=db_path,
        sort_key="start_time",
        reverse=True,
    )
    jobs = [j for j in jobs if not _is_vault_job(j)][:10]
    decisions = _query_unified_rows(
        "SELECT * FROM forge_decisions WHERE status = 'pending' AND is_private = 0",
        db_path=db_path,
        sort_key="created_at",
        reverse=False,
    )
    recent_completed = _query_unified_rows(
        "SELECT * FROM forge_builds WHERE status = 'completed'",
        db_path=db_path,
        sort_key="updated_at",
        reverse=True,
        limit=5,
    )

    lines = ["### ⚒️ VULCAN · FORGE Board", ""]

    if not builds:
        lines.append("**Active Builds:** None")
    else:
        lines.append("**Active Builds**")
        for b in builds:
            st = str(b["status"] or "running").replace("_", " ").title()
            origin = b["origin_thread_id"] or b["origin_channel_id"]
            lines.append(f"- 🔨 {_truncate_label(b['title'], 56)} · {st} (<#{origin}>)")

    if not jobs:
        lines.append("**Active Tasks:** None")
    else:
        if builds:
            lines.append("")
        lines.append("**Active Tasks**")
        for j in jobs:
            st = str(j["status"] or "running").replace("_", " ").title()
            ch_ref = _format_channel_mention(j["channel"])
            job_title = _humanize_job_name(j["name"]) or "Background Task"
            lines.append(f"- ⚙️ {_truncate_label(job_title, 56)} · {st} ({ch_ref})")

    if not decisions:
        lines.append("**Pending Approvals:** None")
    else:
        lines.append("\n**Pending Approvals**")
        for d in decisions:
            lines.append(_format_header_decision_line(d))

    if not recent_completed:
        lines.append("\n**Recently Completed (Last 5):** None")
    else:
        lines.append("\n**Recently Completed (Last 5)**")
        for rb in recent_completed:
            lines.append(f"- ✅ {_truncate_label(rb['title'], 72)}")

    return "\n".join(lines)


def _merge_remote_active_embeds_into_header(
    content: str,
    forge_channel_id: int,
    token: str,
) -> str:
    """Supplement header content with any active build/job embeds currently live in #forge from an unmounted peer container."""
    if _is_live_discord_blocked(requests.get):
        return content
    headers = {"Authorization": f"Bot {token}"}
    try:
        resp = requests.get(
            f"https://discord.com/api/v10/channels/{forge_channel_id}/messages?limit=30",
            headers=headers,
            timeout=10,
        )
        if resp.status_code != 200 or not isinstance(resp.json(), list):
            return content
        messages = resp.json()
    except Exception:
        return content

    remote_build_lines: list[str] = []
    remote_job_lines: list[str] = []
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    content_lower = content.lower()

    for msg in messages:
        try:
            active_hdr_id = get_forge_header_message_id()
            msg_id_raw = msg.get("id", 0)
            if int(msg_id_raw) in (FORGE_HEADER_MESSAGE_ID, active_hdr_id):
                continue
            embeds = msg.get("embeds") or []
            if not embeds:
                continue
            emb = embeds[0]
            title = str(emb.get("title") or "").strip()
            desc = str(emb.get("description") or "").strip()
            first_line = desc.splitlines()[0] if desc else ""
            footer_text = str((emb.get("footer") or {}).get("text") or "")
            id_match = re.search(r"(?:Build\s+ID:\s*|Job\s+ID:\s*|\b)((?:fg|dt)-[A-Za-z0-9_-]+)", footer_text)
            entity_id = id_match.group(1) if id_match else f"msg-{msg_id_raw}"

            is_notice = desc.lstrip().startswith("**NOTICE**")
            is_build_status = desc.startswith(("**RUNNING**", "**QUEUED**", "**AWAITING APPROVAL**"))
            is_job_status = desc.startswith(("**RUNNING**", "**STARTING**"))
            is_active_build = is_build_status and (
                (id_match is not None and entity_id.startswith("fg-"))
                or (
                    id_match is None
                    and not is_notice
                    and bool(re.search(r"\*\*\d+/\d+\*\*\s+chunks\b", first_line))
                )
            )
            is_active_job = is_job_status and (
                (id_match is not None and entity_id.startswith("dt-"))
                or (
                    id_match is None
                    and not is_active_build
                    and not is_notice
                    and "chunks" not in first_line
                    and ("**Command:**" in desc or "· ⏱️ " in first_line)
                )
            )
            if not is_active_build and not is_active_job:
                continue

            ch_match = re.search(r"(<#\d+>)", first_line)
            ch_ref = ch_match.group(1) if ch_match else f"<#{FORGE_CHANNEL_ID}>"
            if (
                _is_vault_origin(ch_ref)
                or str(VAULT_CHANNEL_ID) in first_line
                or bool(re.search(r"(?<!\w)#vault\b", first_line, re.IGNORECASE))
            ):
                continue

            clean_title = re.sub(r"^[^\w\s]+\s*", "", title).strip()
            if is_active_job:
                clean_title = _humanize_job_name(clean_title) or clean_title
            short_title = _truncate_label(clean_title, 56)
            title_key = short_title.lower() if short_title else ""
            if (
                entity_id in seen_ids
                or (id_match and f"`{entity_id}`" in content)
                or (title_key and (title_key in seen_titles or title_key in content_lower))
            ):
                seen_ids.add(entity_id)
                if title_key:
                    seen_titles.add(title_key)
                continue
            seen_ids.add(entity_id)
            if title_key:
                seen_titles.add(title_key)

            m_st = re.match(r"^\*\*([^*]+)\*\*", first_line)
            st_label = (m_st.group(1) if m_st else "RUNNING").title()
            if is_active_build:
                remote_build_lines.append(f"- 🔨 {short_title} · {st_label} ({ch_ref})")
            elif is_active_job:
                remote_job_lines.append(f"- ⚙️ {short_title} · {st_label} ({ch_ref})")
        except Exception:
            continue

    if remote_build_lines:
        if "**Active Builds:** None" in content:
            content = content.replace(
                "**Active Builds:** None",
                "**Active Builds**\n" + "\n".join(remote_build_lines),
                1,
            )
        elif "**Active Builds**\n" in content:
            content = content.replace(
                "**Active Builds**\n",
                "**Active Builds**\n" + "\n".join(remote_build_lines) + "\n",
                1,
            )

    if remote_job_lines:
        if "**Active Tasks:** None" in content:
            content = content.replace(
                "**Active Tasks:** None",
                "**Active Tasks**\n" + "\n".join(remote_job_lines),
                1,
            )
        elif "**Active Tasks**\n" in content:
            content = content.replace(
                "**Active Tasks**\n",
                "**Active Tasks**\n" + "\n".join(remote_job_lines) + "\n",
                1,
            )

    return content


def sync_forge_channel_header(
    db_path: Path | str = FORGE_DB_PATH,
    forge_channel_id: int = FORGE_CHANNEL_ID,
    header_message_id: int = FORGE_HEADER_MESSAGE_ID,
    force: bool = False,
) -> bool:
    """Update the #forge header message in place whenever active builds, tasks, or decisions change."""
    if not force and Path(db_path).resolve() != FORGE_DB_PATH.resolve():
        return False

    if not force and _is_prod_forge_env(db_path):
        try:
            from tools.bridge_state import is_vulcan_agent, is_vulcan_delegated
            is_vulc = is_vulcan_agent()
            is_delegated = is_vulcan_delegated()
        except Exception:
            is_vulc = os.getenv("AGENT_ROLE", "").strip().lower() == "vulcan"
            is_delegated = os.getenv("VULCAN_DELEGATED", "").strip().lower() in {"1", "true", "yes"}
        if not is_vulc and (is_ivy_container() or is_delegated):
            for hb_candidate in (
                DATA_DIR / "vulcan_heartbeat.json",
                Path("/opt/zero/workspace/data/vulcan_heartbeat.json"),
            ):
                try:
                    if hb_candidate.exists() and (time.time() - hb_candidate.stat().st_mtime) < 180:
                        return False
                except Exception:
                    pass

    if not force:
        try:
            prune_completed_build_widgets(db_path=db_path, forge_channel_id=forge_channel_id)
        except Exception:
            pass

    token = _get_discord_token(for_forge_channel=True)
    content = format_forge_channel_header(db_path=db_path)
    if not force and token and _is_prod_forge_env(db_path):
        content = _merge_remote_active_embeds_into_header(content, forge_channel_id, token)

    cache_file = DATA_DIR / ".forge_header_cache.txt"
    if not force and cache_file.exists():
        try:
            if cache_file.read_text(encoding="utf-8") == content:
                return False
        except Exception:
            pass

    wh = _get_vulcan_webhook(db_path=db_path, forge_channel_id=forge_channel_id)
    if not token and not wh:
        return False

    active_header_id = get_forge_header_message_id(header_message_id)
    rendered_payload = f"{content}\n\n*Synced {_short_pt_str()}*"
    msg_payload = {"content": rendered_payload[:1990], "embeds": []}
    try:
        ok_patch, status_code = _patch_forge_channel_message(
            int(active_header_id),
            payload=msg_payload,
            forge_channel_id=forge_channel_id,
            token=token,
            db_path=db_path,
        )
        if ok_patch:
            cache_file.write_text(content, encoding="utf-8")
            return True

        if (
            status_code in (403, 404)
            and _is_prod_forge_env(db_path)
            and int(forge_channel_id) == FORGE_CHANNEL_ID
        ):
            new_id = _post_forge_channel_message(
                payload=msg_payload,
                forge_channel_id=forge_channel_id,
                token=token,
                db_path=db_path,
            )
            if new_id:
                for id_file in (FORGE_HEADER_ID_CACHE_FILE, DATA_DIR / ".forge_header_msg_id.txt"):
                    try:
                        id_file.parent.mkdir(parents=True, exist_ok=True)
                        id_file.write_text(str(new_id), encoding="utf-8")
                    except Exception:
                        pass
                if token:
                    pin_headers = {"Authorization": f"Bot {token}"}
                    if not _is_live_discord_blocked(requests.put):
                        try:
                            requests.put(
                                f"https://discord.com/api/v10/channels/{forge_channel_id}/pins/{new_id}",
                                headers=pin_headers,
                                timeout=10,
                            )
                        except Exception:
                            pass
                    if int(active_header_id) != int(new_id) and not _is_live_discord_blocked(requests.delete):
                        try:
                            requests.delete(
                                f"https://discord.com/api/v10/channels/{forge_channel_id}/pins/{active_header_id}",
                                headers=pin_headers,
                                timeout=10,
                            )
                        except Exception:
                            pass
                cache_file.write_text(content, encoding="utf-8")
                return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# 7. CLI Entrypoint (`python3 /workspace/tools/forge.py ...`)
# ---------------------------------------------------------------------------

def _argv_targets_offload_cmd(argv: list[str]) -> bool:
    """Return True if CLI argv targets an offload subcommand (enqueue, stage-decision, propose, or job start)."""
    positional = [tok for tok in argv if not tok.startswith("-")]
    if not positional:
        return False
    cmd = positional[0]
    if cmd in ("enqueue", "stage-decision", "propose"):
        return True
    if cmd == "job" and len(positional) >= 2 and positional[1] == "start":
        return True
    return False


def _should_clear_offload_for_result(res: Any) -> bool:
    """Return True if a FORGE CLI offload result indicates failure without creating an entity."""
    if not isinstance(res, dict):
        return False
    if res.get("ok") is False or bool(res.get("error")):
        return not (res.get("build_id") or res.get("decision_id") or res.get("task_id"))
    return False


def main():
    parser = argparse.ArgumentParser(description="FORGE — Federated Orchestration, Runtime & Gated Execution CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue", help="Validate and enqueue a ForgePlan JSON file")
    p_enq.add_argument("plan_file", help="Path to ForgePlan JSON file")
    p_enq.add_argument("--no-widget", action="store_true", help="Skip posting initial #forge Discord widget")
    p_enq.add_argument("--allow-overlap", action="store_true", help="Allow enqueueing even if target_files overlap an active build")

    p_st = sub.add_parser("status", help="Show FORGE queue digest or specific build status")
    p_st.add_argument("--build-id", default="", help="Specific build ID")
    p_st.add_argument("--channel-id", type=int, default=ZERO_OPS_CHANNEL_ID)

    p_dec = sub.add_parser("stage-decision", help="Stage an inline Decision Card")
    p_dec.add_argument("--category", required=True)
    p_dec.add_argument("--title", required=True)
    p_dec.add_argument("--summary", required=True)
    p_dec.add_argument("--handler", required=True)
    p_dec.add_argument("--payload", required=True, help="JSON string payload")
    p_dec.add_argument("--channel-id", type=int, default=ZERO_CHAT_CHANNEL_ID)
    p_dec.add_argument("--ttl", type=float, default=DEFAULT_DECISION_TTL_SECONDS)
    p_dec.add_argument("--wake-prompt", default=None, help="Optional bounded wake prompt to trigger on approval success")
    p_dec.add_argument("--post", action="store_true", help="Post immediately via Discord REST API")

    sub.add_parser("reconcile", help="Run boot reconciliation and worktree cleanup")

    p_land = sub.add_parser("land", help="Land a read-only preserved FORGE branch onto the default branch")
    p_land.add_argument("branch_or_build_id", help="Preserved branch name or FORGE build ID (fg-*)")
    p_land.add_argument("--repo", default="", help="Target repository directory (optional for fg-* build IDs)")
    p_land.add_argument("--default-branch", default="", help="Default branch name override")
    p_land.add_argument("--ff-only", action="store_true", help="Fast-forward merge locally instead of opening/merging a GitHub PR")
    p_land.add_argument("--db-path", default=str(FORGE_DB_PATH), help=argparse.SUPPRESS)

    # Native `forge.py job <action>` subcommands (absorbs detached_runner.py)
    p_job = sub.add_parser("job", help="Manage detached background shell jobs in forge_jobs")
    job_sub = p_job.add_subparsers(dest="job_action", required=True)

    j_start = job_sub.add_parser("start", help="Spawn a detached background job")
    j_start.add_argument("--command", "-c", required=True, help="Shell command to execute")
    j_start.add_argument("--channel", default="", help="Originating Discord channel (defaults to DISCORD_CHANNEL_ID or zero-chat)")
    j_start.add_argument("--name", "-n", default="", help="Human-readable name for the job")
    j_start.add_argument("--timeout", "-t", type=int, default=3600, help="Timeout in seconds")
    j_start.add_argument("--cwd", default="/workspace", help="Working directory")
    j_start.add_argument("--notify-on-success", action="store_true", default=True)
    j_start.add_argument("--silent-on-success", dest="notify_on_success", action="store_false")
    j_start.add_argument("--no-synthesize", dest="synthesize", action="store_false", default=True)
    j_start.add_argument("--allow-duplicate", action="store_true", default=False)
    j_start.add_argument("--skip-preflight", action="store_true", default=False, help="Skip detached job pre-flight validation")

    j_status = job_sub.add_parser("status", help="Check status of a detached job")
    j_status.add_argument("task_id", help="Job ID")

    j_list = job_sub.add_parser("list", help="List recent detached jobs")
    j_list.add_argument("--limit", type=int, default=10)

    j_cancel = job_sub.add_parser("cancel", help="Cancel a running detached job")
    j_cancel.add_argument("task_id", help="Job ID")

    j_logs = job_sub.add_parser("logs", help="Tail logs for a detached job")
    j_logs.add_argument("task_id", help="Job ID")
    j_logs.add_argument("--lines", "-n", type=int, default=30)

    # Internal workers
    p_bw = sub.add_parser("_build_worker", help=argparse.SUPPRESS)
    p_bw.add_argument("build_id", help="Build ID")
    p_bw.add_argument("--db-path", default=str(FORGE_DB_PATH))

    p_jw = sub.add_parser("_job_worker", help=argparse.SUPPRESS)
    p_jw.add_argument("task_id", help="Task ID")
    p_jw.add_argument("--db-path", default=str(FORGE_DB_PATH))

    try:
        args = parser.parse_args()
    except SystemExit as exc:
        if exc.code not in (0, None) and _argv_targets_offload_cmd(sys.argv[1:]):
            clear_offload_dispatched()
        raise
    if args.cmd == "enqueue":
        try:
            plan_data = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))
            res = enqueue_build(
                plan_data,
                post_widget=not args.no_widget,
                allow_overlap=args.allow_overlap,
                check_approval_gate=True,
            )
            if _should_clear_offload_for_result(res):
                clear_offload_dispatched()
            print(json.dumps(res, indent=2))
        except BaseException:
            clear_offload_dispatched()
            raise
    elif args.cmd == "status":
        if args.build_id:
            print(render_build_widget_text(args.build_id))
        else:
            print(format_queue_digest(request_channel_id=args.channel_id))
    elif args.cmd == "stage-decision":
        try:
            res = stage_decision(
                category=args.category,
                title=args.title,
                summary=args.summary,
                handler_type=args.handler,
                payload=json.loads(args.payload),
                channel_id=args.channel_id,
                ttl_seconds=args.ttl,
                post_to_discord=args.post,
                wake_prompt=args.wake_prompt,
            )
            if _should_clear_offload_for_result(res):
                clear_offload_dispatched()
            print(json.dumps(res, indent=2))
        except BaseException:
            clear_offload_dispatched()
            raise
    elif args.cmd == "reconcile":
        print(json.dumps(reconcile_forge_on_boot(), indent=2))
    elif args.cmd == "land":
        res = land_preserved_branch(
            args.branch_or_build_id,
            repo_dir=args.repo or None,
            default_branch=args.default_branch or None,
            ff_only=args.ff_only,
            db_path=args.db_path,
        )
        print(json.dumps(res, indent=2))
        if not res.get("ok"):
            sys.exit(1)
    elif args.cmd == "_build_worker":
        sup = ForgeSupervisor(db_path=args.db_path)
        sup.run_build_pipeline(args.build_id)
    elif args.cmd == "_job_worker":
        _run_job_worker(args.task_id, db_path=args.db_path)
    elif args.cmd == "job":
        if args.job_action == "start":
            try:
                res = start_job(
                    command=args.command,
                    channel=args.channel,
                    name=args.name,
                    timeout=args.timeout,
                    cwd=args.cwd,
                    notify_on_success=args.notify_on_success,
                    synthesize=args.synthesize,
                    allow_duplicate=args.allow_duplicate,
                    skip_preflight=args.skip_preflight,
                )
                if _should_clear_offload_for_result(res):
                    clear_offload_dispatched()
                print(json.dumps(res, indent=2))
            except BaseException:
                clear_offload_dispatched()
                raise
        elif args.job_action == "status":
            print(json.dumps(get_job_status(args.task_id), indent=2))
        elif args.job_action == "list":
            print(json.dumps(list_jobs(limit=args.limit), indent=2))
        elif args.job_action == "cancel":
            print(json.dumps(cancel_job(args.task_id), indent=2))
        elif args.job_action == "logs":
            meta = _read_job_meta(args.task_id)
            if not meta:
                print(f"Error: Task '{args.task_id}' not found.", file=sys.stderr)
                sys.exit(1)
            log_path = Path(meta["log_file"])
            if not log_path.exists():
                print("Log file empty or not yet created.")
                sys.exit(0)
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
                tail = lines[-args.lines:] if len(lines) > args.lines else lines
                sys.stdout.write("".join(tail))


if __name__ == "__main__":
    main()
