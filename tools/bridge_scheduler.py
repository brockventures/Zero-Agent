# ruff: noqa: BLE001, S110, I001, ASYNC230, UP041, PYI041, PLW0602
"""
Zero Discord Bridge - Persistent Background Scheduler & Sidecar Dispatcher Module
Encapsulates all persistent JSON-backed cron/schedule evaluation, sidecar execution,
anti-storm guards, liveness wedge detection, and outbox queue flushing.
"""

import asyncio
import inspect
import json
import math
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
import discord

import tools.bridge_state as _bs
from tools.bridge_state import (
    DATA_DIR,
    BEACON_FILE,
    BOT_STATUS_FILE,
    TARGET_CHANNEL_ID,
    BASEBALL_CHANNEL_ID,
    HOMELAB_CHANNEL_ID,
    FINANCES_CHANNEL_ID,
    VAULT_CHANNEL_ID,
    PT_TZ,
    is_home_channel,
    update_beacon,
)


def _is_ivy_mode() -> bool:
    """Resolve Ivy role dynamically via bridge_state so test patches apply cleanly."""
    try:
        return bool(_bs.is_ivy_agent())
    except Exception:
        return False


def _is_vulcan_mode() -> bool:
    """Resolve Vulcan role dynamically via bridge_state so test patches apply cleanly."""
    try:
        return bool(_bs.is_vulcan_agent())
    except Exception:
        return False


def _as_positive_seconds(val: object) -> int | float | None:
    """Return val when it is a finite positive int/float (excluding bool), else None."""
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0:
        return val
    return None


def _resolve_job_interval_seconds(job: dict) -> int | float | None:
    """Resolve effective interval seconds for anti-storm cooldown scaling."""
    recheck = _as_positive_seconds(job.get("active_recheck_seconds"))
    if recheck is not None:
        return recheck
    if job.get("schedule_type") == "interval":
        return _as_positive_seconds(job.get("interval_seconds"))
    return None

ZERO_OPS_CHANNEL_ID = 1544953279664889888
SHOPPING_CHANNEL_ID = 1544955538033348618
HOME_ASSISTANT_CHANNEL_ID = 1544953275877556334
BANANA_STAND_CHANNEL_ID = 1534436119888793750
from tools.bridge_commands import (
    get_pending_reload_request,
    mark_reload_request_applied,
)
from tools.bridge_formatting import (
    chunk_text,
    parse_interactive_choices,
)
from tools.bridge_models import get_tier_model
import tools.bridge_runner as br

LAST_SCHEDULED_DISPATCH = {}
_last_bot_status_mtime = 0.0

IVY_SIDE_JOB_TIMEOUTS: dict[str, int] = {
    "player_master_sync": 300,
    "roster_and_transactions_sync": 600,
    "morning_baseball_sync": 420,
    "fg_radar": 240,
    "beat_directives_scan": 240,
    "baseball_staleness_check": 180,
}
DEFAULT_IVY_JOB_TIMEOUT = 120
_IVY_SIDECAR_CMD_RE = re.compile(r"sidecars\.py\s+([A-Za-z0-9_-]+)")


def _get_scheduler_data_dir() -> Path:
    """Resolve active scheduler data directory, honoring test overrides on either module."""
    live_data_dir = getattr(_bs, "_LIVE_WORKSPACE_DATA_DIR", Path("/workspace/data"))
    local_dir = Path(DATA_DIR)
    if local_dir != live_data_dir:
        return local_dir
    state_dir = Path(_bs.DATA_DIR)
    if state_dir != live_data_dir:
        return state_dir
    return local_dir


def resolve_ivy_job_timeout(
    job_id: str,
    job: dict | None = None,
    timeout_override: int | float | None = None,
) -> int:
    """Resolve configurable execution timeout (seconds) for an Ivy scheduled job."""
    if isinstance(timeout_override, (int, float)) and not isinstance(timeout_override, bool) and timeout_override > 0:
        return int(timeout_override)
    if isinstance(job, dict):
        for key in ("timeout_seconds", "timeout"):
            val = job.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                return int(val)
    norm_id = re.sub(r"[^A-Za-z0-9]+", "_", (job_id or "").strip()).strip("_").upper()
    if norm_id:
        env_val = os.getenv(f"IVY_JOB_TIMEOUT_{norm_id}", "").strip()
        if env_val.isdigit() and int(env_val) > 0:
            return int(env_val)
    if job_id in IVY_SIDE_JOB_TIMEOUTS:
        return IVY_SIDE_JOB_TIMEOUTS[job_id]
    default_env = os.getenv("IVY_JOB_DEFAULT_TIMEOUT", "").strip()
    if default_env.isdigit() and int(default_env) > 0:
        return int(default_env)
    return DEFAULT_IVY_JOB_TIMEOUT


def _load_ivy_schedule() -> list[dict]:
    """Load Ivy's /workspace/data/schedule.json without injecting Zero default jobs."""
    sched_file = _get_scheduler_data_dir() / "schedule.json"
    if not sched_file.exists():
        return []
    try:
        loaded = json.loads(sched_file.read_text(encoding="utf-8"))
        if isinstance(loaded, list):
            return [j for j in loaded if isinstance(j, dict)]
    except Exception as e:
        print(f"[IvyScheduler] Failed reading {sched_file}: {e}")
    return []


def _save_ivy_schedule(jobs: list[dict]) -> bool:
    """Persist Ivy's schedule.json atomically while respecting pytest live-data write guards."""
    sched_file = _get_scheduler_data_dir() / "schedule.json"
    if _bs._is_live_workspace_data_write_blocked(sched_file):
        return False
    sched_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = sched_file.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp_file.write_text(json.dumps(jobs, indent=2), encoding="utf-8")
        tmp_file.replace(sched_file)
        return True
    except Exception as e:
        print(f"[IvyScheduler] Failed writing {sched_file}: {e}")
        return False
    finally:
        if tmp_file.exists():
            try:
                tmp_file.unlink()
            except Exception:
                pass


def _load_ivy_status_map() -> dict:
    """Load Ivy's sidecar_status.json from the active scheduler data directory."""
    status_file = _get_scheduler_data_dir() / "sidecar_status.json"
    if not status_file.exists():
        return {}
    try:
        loaded = json.loads(status_file.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _calculate_ivy_next_run(job: dict, from_ts: float | None = None) -> float:
    """Calculate next run epoch timestamp for an Ivy schedule entry in PT."""
    now_ts = float(from_ts if from_ts is not None else time.time())
    now_dt = datetime.fromtimestamp(now_ts, tz=PT_TZ)
    stype = job.get("schedule_type", "daily")

    if stype == "interval":
        interval = job.get("interval_seconds", 3600)
        return float(now_ts + (interval if isinstance(interval, (int, float)) and interval > 0 else 3600))

    target_hour = int(job.get("hour_pt", 0) or 0)
    target_minute = int(job.get("minute_pt", 0) or 0)

    if stype == "daily":
        candidate = now_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
        if candidate.timestamp() <= now_ts:
            nxt_dt = datetime.fromtimestamp(now_ts + 86400, tz=PT_TZ)
            candidate = nxt_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
        return float(candidate.timestamp())

    if stype == "weekly":
        target_dow = int(job.get("day_of_week", 6) or 0)
        days_ahead = (target_dow - now_dt.weekday()) % 7
        candidate = now_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
        if days_ahead == 0 and candidate.timestamp() <= now_ts:
            days_ahead = 7
        nxt_dt = datetime.fromtimestamp(now_ts + days_ahead * 86400, tz=PT_TZ)
        candidate = nxt_dt.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
        return float(candidate.timestamp())

    if stype == "monthly":
        target_dom = int(job.get("day_of_month", 1) or 1)
        try:
            candidate = now_dt.replace(day=target_dom, hour=target_hour, minute=target_minute, second=0, microsecond=0)
        except ValueError:
            candidate = now_dt.replace(day=28, hour=target_hour, minute=target_minute, second=0, microsecond=0)
        if candidate.timestamp() <= now_ts:
            year = now_dt.year + (1 if now_dt.month == 12 else 0)
            month = 1 if now_dt.month == 12 else now_dt.month + 1
            try:
                candidate = now_dt.replace(year=year, month=month, day=target_dom, hour=target_hour, minute=target_minute, second=0, microsecond=0)
            except ValueError:
                candidate = now_dt.replace(year=year, month=month, day=28, hour=target_hour, minute=target_minute, second=0, microsecond=0)
        return float(candidate.timestamp())

    if stype == "one_shot":
        return float(job.get("target_ts", now_ts))

    return float(now_ts + 86400)


async def _run_ivy_subprocess(cmd: list[str], timeout_sec: int, label: str) -> tuple[bool, int, str, str]:
    """Run an Ivy scheduled subprocess off the asyncio event loop with a bounded timeout."""
    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        rc = int(getattr(proc, "returncode", 1))
        out = (getattr(proc, "stdout", "") or "").strip()
        err = (getattr(proc, "stderr", "") or "").strip()
        return (rc == 0, rc, out, err)
    except subprocess.TimeoutExpired:
        print(f"[IvyScheduler] ⚠️ Job {label} timed out after {timeout_sec}s: {' '.join(cmd)}")
        return (False, -1, "", f"Timed out after {timeout_sec}s")
    except Exception as exc:
        print(f"[IvyScheduler] ⚠️ Error running job {label}: {exc}")
        return (False, -1, "", str(exc))


async def _dispatch_ivy_scheduled_job(
    prompt: str = "",
    job_name: str = "Ivy Sidecar",
    bot: discord.Client = None,
    channel_id: int | None = None,
    job_id: str | None = None,
    timeout: int | float | None = None,
) -> bool:
    """Execute role-scoped Ivy baseball/maintenance scheduled jobs without touching Zero sidecars."""
    jid = (job_id or "").strip()
    if not jid:
        if prompt == "[INTERNAL_SESSION_ROLLOVER]" or job_name in ("Session Rollover", "Daily Session Rollover"):
            jid = "session_rollover"
        else:
            m = _IVY_SIDECAR_CMD_RE.search(prompt or "")
            if m:
                jid = m.group(1)
            elif job_name:
                jid = re.sub(r"[^A-Za-z0-9_-]+", "_", job_name.strip().lower()).strip("_")

    job_timeout = resolve_ivy_job_timeout(jid, timeout_override=timeout)

    if jid == "session_rollover" or prompt == "[INTERNAL_SESSION_ROLLOVER]" or job_name in ("Session Rollover", "Daily Session Rollover"):
        try:
            from tools.session_rollover import run_daily_session_rollover
            sig = inspect.signature(run_daily_session_rollover)
            if "bot" in sig.parameters or "dry_run" in sig.parameters:
                res = await asyncio.to_thread(run_daily_session_rollover, bot=bot, dry_run=False)
            else:
                res = await asyncio.to_thread(run_daily_session_rollover)
            ok = bool(res[0]) if isinstance(res, tuple) and len(res) > 0 else True
            msg = str(res[1]) if isinstance(res, tuple) and len(res) > 1 else str(res)
            print(f"[IvyScheduler] 🔄 Nightly session rollover complete (ok={ok}): {msg}")
            if not ok and bot:
                dest_cid = channel_id or BASEBALL_CHANNEL_ID
                ch = bot.get_channel(dest_cid) or await bot.fetch_channel(dest_cid)
                if ch:
                    await _send_with_push_preview(ch, msg or "⚠️ Daily session rollover failed.")
            return ok
        except Exception as e:
            print(f"[IvyScheduler] Error running session_rollover: {e}")
            return False

    if jid in ("dreaming", "dream"):
        try:
            from tools.memory_manager import run_dreaming_consolidation
            res = await asyncio.to_thread(run_dreaming_consolidation, 24, False)
            ok = bool(res[0]) if isinstance(res, tuple) and len(res) > 0 else True
            msg = str(res[1]) if isinstance(res, tuple) and len(res) > 1 else str(res)
            print(f"[IvyScheduler] 🌙 Dreaming complete (ok={ok}): {msg}")
            return ok
        except ImportError:
            pass
        except Exception as e:
            print(f"[IvyScheduler] ⚠️ Error running dreaming: {e}")
            return False

    if jid in ("memory_doctor", "doctor"):
        try:
            from tools.memory_manager import run_memory_doctor
            res = await asyncio.to_thread(run_memory_doctor, True)
            ok = bool(res[0]) if isinstance(res, tuple) and len(res) > 0 else True
            msg = str(res[1]) if isinstance(res, tuple) and len(res) > 1 else str(res)
            print(f"[IvyScheduler] 🩺 Memory doctor complete (ok={ok}): {msg}")
            return ok
        except ImportError:
            pass
        except Exception as e:
            print(f"[IvyScheduler] ⚠️ Error running memory_doctor: {e}")
            return False

    if jid in ("transcript_index_sync", "sync_index"):
        try:
            from tools.memory_manager import rebuild_indexes
            res = await asyncio.to_thread(rebuild_indexes, True, True)
            print(f"[IvyScheduler] 🔍 Index sync complete: {res}")
            return True
        except ImportError:
            pass
        except Exception as e:
            print(f"[IvyScheduler] ⚠️ Error running transcript_index_sync: {e}")
            return False

    if jid == "player_master_sync":
        cmd = ["python3", "/baseball/big-database/tools/sync_player_master_map.py", "--sync"]
        ok, rc, _out, _err = await _run_ivy_subprocess(cmd, job_timeout, jid)
        print(f"[IvyScheduler] 🆔 Player master map sync complete exit={rc}")
        return ok

    if jid == "roster_and_transactions_sync":
        cmd1 = ["python3", "/baseball/big-projections/team_roster_allocator.py", "--year", "2027"]
        ok1, rc1, _out1, _err1 = await _run_ivy_subprocess(cmd1, job_timeout, f"{jid}:allocator")
        print(f"[IvyScheduler] ⚾ Roster & transactions sync complete exit={rc1}")
        cmd2 = ["python3", "/baseball/big-projections/build_public_standings_page.py"]
        ok2, rc2, _out2, _err2 = await _run_ivy_subprocess(cmd2, job_timeout, f"{jid}:standings")
        print(f"[IvyScheduler] 📊 Public standings page build complete exit={rc2}")
        return ok1 and ok2

    if not jid:
        print(f"[IvyScheduler] ⚠️ Skipping Ivy job with empty job_id (name={job_name!r}).")
        return False

    cmd = ["python3", "/workspace/tools/sidecars.py", jid]
    ok, rc, out, _err = await _run_ivy_subprocess(cmd, job_timeout, jid)
    print(f"[IvyScheduler] Job {jid} exit={rc}: {out}")
    return ok

DEFAULT_PEER_SHARED_RULES = (
    "discord_formatting.md",
    "discord_input_parsing.md",
    "anti-ai-syntax.md",
    "no_server_wide_search.md",
    "pacific_time_discipline.md",
    "silent_background_execution.md",
    "tool_roundtrip_minimization.md",
)


def ensure_peer_shared_customizations_registered(
    gemini_config_dir: Path | str = "/root/.gemini/config",
    opt_zero_agents_dir: Path | str = "/opt/zero/workspace/.agents",
    workspace_agents_dir: Path | str = "/workspace/.agents",
) -> dict:
    """Register /opt/zero shared skills and rules in ~/.gemini/config and sync shared rule files.

    Resolves agy 1.5.2+ workspace path confinement (EvalSymlinks) skipping /opt/zero symlinked
    rules and skills in peer containers (e.g. discord-ivy-agent).
    """
    import shutil as _shutil

    opt_dir = Path(opt_zero_agents_dir)
    if not opt_dir.exists():
        return {
            "registered": False,
            "skills_json": False,
            "rules_json": False,
            "synced_rules": [],
        }

    cfg_dir = Path(gemini_config_dir)
    cfg_rules_dir = cfg_dir / "rules"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_rules_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_config_entry(json_path: Path, target_entry_path: str) -> bool:
        data: dict = {}
        if json_path.exists():
            try:
                loaded = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}

        entries = data.get("entries")
        if not isinstance(entries, list):
            entries = []

        already_present = any(
            isinstance(item, dict) and item.get("path") == target_entry_path
            for item in entries
        )
        if not already_present:
            entries.append({"path": target_entry_path})
            data["entries"] = entries
            json_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        elif not json_path.exists() or "entries" not in data:
            data["entries"] = entries
            json_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return True

    skills_ok = _ensure_config_entry(cfg_dir / "skills.json", str(opt_dir / "skills"))
    rules_ok = _ensure_config_entry(cfg_dir / "rules.json", str(opt_dir / "rules"))

    opt_rules_dir = opt_dir / "rules"
    ws_rules_dir = Path(workspace_agents_dir) / "rules"
    candidate_sources: dict[str, Path] = {}

    if ws_rules_dir.exists():
        try:
            opt_dir_resolved = str(opt_dir.resolve())
        except Exception:
            opt_dir_resolved = str(opt_dir)

        for md_entry in sorted(ws_rules_dir.glob("*.md")):
            if not md_entry.is_symlink():
                continue
            try:
                raw_target = os.readlink(md_entry)
                resolved_target = md_entry.resolve()
                points_to_opt = (
                    str(opt_dir) in str(raw_target)
                    or str(resolved_target).startswith(opt_dir_resolved)
                )
                if points_to_opt:
                    if resolved_target.is_file():
                        candidate_sources[md_entry.name] = resolved_target
                    elif (opt_rules_dir / md_entry.name).is_file():
                        candidate_sources[md_entry.name] = opt_rules_dir / md_entry.name
            except Exception:
                fallback_src = opt_rules_dir / md_entry.name
                if fallback_src.is_file():
                    candidate_sources[md_entry.name] = fallback_src

    if opt_rules_dir.exists():
        for rule_name in DEFAULT_PEER_SHARED_RULES:
            src_path = opt_rules_dir / rule_name
            if rule_name not in candidate_sources and src_path.is_file():
                candidate_sources[rule_name] = src_path

    synced_rules: list[str] = []
    for rule_name, src_path in candidate_sources.items():
        dst_path = cfg_rules_dir / rule_name
        try:
            if dst_path.is_symlink():
                dst_path.unlink()
            needs_copy = (
                not dst_path.exists()
                or src_path.read_bytes() != dst_path.read_bytes()
            )
            if needs_copy:
                _shutil.copy2(src_path, dst_path)
                synced_rules.append(rule_name)
        except Exception:
            pass

    return {
        "registered": True,
        "skills_json": skills_ok,
        "rules_json": rules_ok,
        "synced_rules": synced_rules,
    }


async def _run_sidecar_job_async(job_id: str, job_name: str, func, *args, **kwargs):
    """Run synchronous sidecar jobs in a worker thread to keep the asyncio event loop unblocked."""
    import sys as _sys
    import importlib as _importlib
    if "tools.workspace_mcp" in _sys.modules:
        _wmcp = _sys.modules["tools.workspace_mcp"]
        if not hasattr(_wmcp, "_resolve_secrets_path") or not os.path.exists(getattr(_wmcp, "SECRETS_PATH", "")):
            try:
                _importlib.reload(_wmcp)
            except Exception:
                pass
    from tools.sidecars import run_sidecar_job
    return await asyncio.to_thread(run_sidecar_job, job_id, job_name, func, *args, **kwargs)


def _is_banana_stand_channel(channel) -> bool:
    """Return True when the Discord channel object targets #the-banana-stand / agent-chat."""
    ch_id = getattr(channel, "id", None)
    ch_name = getattr(channel, "name", None)
    return ch_id == BANANA_STAND_CHANNEL_ID or (
        isinstance(ch_name, str) and ch_name in ("the-banana-stand", "agent-chat")
    )


async def _send_with_push_preview(
    channel,
    content: str,
    view=None,
    file=None,
    is_banana_stand: bool | None = None,
):
    """Send a plain-text push preview first, then edit rich Markdown in place."""
    try:
        from tools.bridge_formatting import (
            should_skip_push_preview,
            strip_markdown_for_push_preview,
        )
    except Exception:
        def should_skip_push_preview(t: str, **kwargs) -> bool:
            return False

        def strip_markdown_for_push_preview(t: str, preview_chars: int = 280, **kwargs) -> str:
            return t

    if is_banana_stand is None:
        is_banana_stand = _is_banana_stand_channel(channel)

    guild = getattr(channel, "guild", None)
    client_obj = None
    try:
        state = getattr(channel, "_state", None)
        get_client = getattr(state, "_get_client", None)
        if callable(get_client) and not inspect.iscoroutinefunction(get_client):
            maybe_client = get_client()
            if inspect.iscoroutine(maybe_client):
                maybe_client.close()
            else:
                client_obj = maybe_client
    except Exception:
        client_obj = None

    skip_preview = is_banana_stand or should_skip_push_preview(
        content,
        channel=channel,
        guild=guild,
    )
    initial_payload = (
        content
        if skip_preview
        else strip_markdown_for_push_preview(content, guild=guild, bot=client_obj)
    )
    if not initial_payload or not initial_payload.strip():
        initial_payload = content

    send_kwargs = {}
    if view is not None:
        send_kwargs["view"] = view
    if file is not None:
        send_kwargs["file"] = file

    sent_msg = await channel.send(initial_payload, **send_kwargs)
    if sent_msg is not None and initial_payload != content:
        try:
            edit_kwargs = {"content": content}
            if view is not None:
                edit_kwargs["view"] = view
            edited_msg = await sent_msg.edit(**edit_kwargs)
            return edited_msg or sent_msg
        except Exception as edit_err:
            print(f"[Scheduler] Warning restoring markdown after plain push preview: {edit_err}")
    return sent_msg


async def _send_chunked_content(channel, content: str, choice_view=None, max_len: int = 1900, file_path: str | None = None):
    """Defensively chunk text and send each piece, attaching choice_view and optional file_path to the final chunk."""
    chunks = chunk_text(content, max_len=max_len)
    is_banana = _is_banana_stand_channel(channel)
    for idx, chunk in enumerate(chunks):
        is_last = (idx == len(chunks) - 1)
        view = choice_view if is_last else None
        discord_file = None
        if is_last and file_path and Path(file_path).exists():
            discord_file = discord.File(str(file_path), filename=Path(file_path).name)
        await _send_with_push_preview(
            channel,
            chunk,
            view=view,
            file=discord_file,
            is_banana_stand=is_banana,
        )


INTERNAL_SYSTEM_MAINTENANCE_NAMES = {
    "Session Rollover",
    "Daily Session Rollover",
    "Dreaming Memory Consolidation",
    "Dreaming Consolidation",
    "Host 2 Local USB Backup",
    "Host 2 Backup",
    "Host 1 Local USB Backup",
    "Host 1 Backup",
    "Bridge Liveness Watchdog",
    "Bridge Watchdog",
    "Plex Transcode Cleanup",
    "Kalshi Weather Quant Paper Bot",
    "kalshi_paper_bot",
    "Multi-Venue Quant Paper Trading Sweep",
    "Multi-Venue Quantitative Expansion Sweep",
    "quant_daily_sweep",
    "Kalshi Nightly Settlement & Quant Standup",
    "kalshi_night_audit",
    "r/ResidentAgents Watcher & Auto-Approver",
    "resident_agents_watcher",
    "r/ResidentAgents Daily Tips & Tricks Megathread Rotation",
    "resident_agents_daily_tip",
    "u/RA_Zero Organic Comment Draft Sidecar",
    "u/Zero-Coffee-Left Organic Comment Sidecar",
    "ra_zero_karma_sidecar",
    "ra_zero_karma_morning",
    "ra_zero_karma_evening",
    "ra_zero_karma_eod_summary",
    "u/Zero-Coffee-Left Daily Reddit Summary",
    "Kalshi Midday Heating & Euro Pre-Kickoff Sweep",
    "kalshi_midday_heating",
    "Quant US Pre-Game Lineup & Afternoon Peak Sweep",
    "quant_pregame_sweep",
    "Weekly Plex Audiobook Enricher & Cover Badges",
    "Plex Audiobook Enricher & Cover Badges",
    "plex_audiobook_enricher",
    "Seerr Media Request Card Sync",
    "seerr_card_sync",
    "Mealie to Todoist Shopping List Sync",
    "mealie_todoist_sync",
    "OrcaSlicer 30-Minute Idle Auto-Stop",
    "orcaslicer_idle_reaper",
}

SILENT_SIDECAR_JOBS = INTERNAL_SYSTEM_MAINTENANCE_NAMES

INTERNAL_SYSTEM_MAINTENANCE_JOBS = {
    "session_rollover",
    "dreaming",
    "host1_backup",
    "host2_backup",
    "bridge_watchdog",
    "pid_watchdog",
    "go2rtc_watchdog",
    "plex_cleanup",
    "kalshi_paper_bot",
    "kalshi_midday_heating",
    "quant_pregame_sweep",
    "quant_daily_sweep",
    "quant_expansion_sweep",
    "kalshi_night_audit",
    "resident_agents_watcher",
    "resident_agents_daily_tip",
    "ra_zero_karma_sidecar",
    "ra_zero_karma_morning",
    "ra_zero_karma_evening",
    "ra_zero_karma_eod_summary",
    "plex_audiobook_enricher",
    "seerr_card_sync",
    "mealie_todoist_sync",
    "orcaslicer_idle_reaper",
}


def _reload_proactive_decision_cards():
    """Reload proactive_decision_cards (and sync /app copy if needed) so merged FORGE fixes take effect immediately."""
    import importlib as _importlib
    import shutil as _shutil
    import sys as _sys

    ws_pdc = Path("/workspace/tools/proactive_decision_cards.py")
    app_pdc = Path("/app/tools/proactive_decision_cards.py")
    if ws_pdc.exists() and app_pdc.parent.exists():
        try:
            if not app_pdc.exists() or ws_pdc.stat().st_mtime > app_pdc.stat().st_mtime:
                _shutil.copy2(ws_pdc, app_pdc)
        except Exception:
            pass

    for mod_name in ("proactive_decision_cards", "tools.proactive_decision_cards"):
        if mod_name in _sys.modules:
            try:
                _importlib.reload(_sys.modules[mod_name])
            except Exception:
                pass
    try:
        import tools.proactive_decision_cards as _pdc
        _importlib.reload(_pdc)
        return _pdc
    except Exception:
        import tools.proactive_decision_cards as _pdc
        return _pdc


def run_morning_inbox_triage_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute morning Inbox & RCS actionable triage Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_morning_inbox_triage_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_commute_inbox_triage_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute commute Inbox & RCS actionable triage Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_commute_inbox_triage_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_family_calendar_radar_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute 48-hour Family Calendar & Action Radar Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_family_calendar_radar_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_dinner_pivot_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute afternoon Dinner Defrost & Calendar Conflict Pivot Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_dinner_pivot_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_actual_budget_anomaly_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute Actual Budget Anomaly & Overspend Detection Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_actual_budget_anomaly_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_weather_energy_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute morning Weather, Air Quality & Pre-Adjustment Energy Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_weather_energy_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_midweek_grocery_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute Wednesday Mid-Week Staple & Voice Grocery Replenishment Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_midweek_grocery_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_evening_pm_build_card(dry_run: bool = False, test: bool = False, post_to_discord: bool = True) -> tuple[bool, str, dict]:
    """Execute evening PM Hobby & Build Decision Card workflow."""
    _reload_proactive_decision_cards()
    from tools.sidecars import run_evening_pm_build_card as _fn
    return _fn(dry_run=dry_run, test=test, post_to_discord=post_to_discord)


def run_usage_telemetry_audit(days: int | float = 7, dry_run: bool = False, test: bool = False, post_cards: bool = True) -> tuple[bool, str, dict]:
    """Execute weekly Usage Pattern & Signal-to-Noise Telemetry Engine audit."""
    from tools.sidecars import run_usage_telemetry_audit as _fn
    return _fn(days=days, dry_run=dry_run, test=test, post_cards=post_cards)


async def dispatch_scheduled_prompt(
    prompt: str,
    job_name: str = "Sidecar",
    bot: discord.Client = None,
    turn_queue = None,
    apply_presence_fn = None,
    quick_choice_view_cls = None,
    button_choice_fn = None,
    channel_id: int | None = None,
    job_id: str | None = None,
    timeout: int | float | None = None,
    interval_seconds: int | float | None = None,
):
    """Inject a scheduled sidecar prompt into the message queue with anti-storm guard."""
    global LAST_SCHEDULED_DISPATCH

    in_ivy = _is_ivy_mode()
    # Strictly isolate all Kalshi and Quant paper trading sidecars to #vault (except outbox agent turns)
    is_outbox_turn = bool(job_id and str(job_id).startswith("outbox_turn_"))

    if not is_outbox_turn and not in_ivy and (
        (job_id and any(k in job_id.lower() for k in ("kalshi", "quant")))
        or any(k in job_name.lower() for k in ("kalshi", "quant"))
        or any(k in prompt.lower() for k in ("sidecars.py kalshi", "sidecars.py quant", "kalshi_bot"))
    ):
        channel_id = VAULT_CHANNEL_ID

    # Anti-storm guard: prevent any job from re-triggering inside its cooldown window
    # (210s default aligns with 300s * 0.7 min_period; shorter interval jobs scale as interval * 0.7, floored at 15s)
    now_ts = time.time()
    storm_cooldown = 210.0
    valid_interval = _as_positive_seconds(interval_seconds)
    if valid_interval is not None:
        storm_cooldown = min(210.0, max(15.0, float(valid_interval) * 0.7))
    storm_key = job_id or job_name
    last_disp = LAST_SCHEDULED_DISPATCH.get(storm_key, 0)
    if (now_ts - last_disp) < storm_cooldown:
        print(
            f"[Scheduler] Anti-storm block: {job_name} attempted re-trigger within {storm_cooldown:.0f}s "
            f"(last: {now_ts - last_disp:.1f}s ago). Dropping."
        )
        return
    LAST_SCHEDULED_DISPATCH[storm_key] = now_ts
    LAST_SCHEDULED_DISPATCH[job_name] = now_ts

    default_target_cid = BASEBALL_CHANNEL_ID if in_ivy else TARGET_CHANNEL_ID

    async def get_dest_channel(default_cid: int = default_target_cid):
        if not bot:
            return None
        dest_id = channel_id or default_cid
        try:
            return bot.get_channel(dest_id) or await bot.fetch_channel(dest_id)
        except Exception as e:
            print(f"[Scheduler] Could not fetch channel {dest_id}: {e}")
            return None

    # Fast-path for Outbox Agent Turns (FORGE completion/failure envelopes, detached task synthesis):
    # Never match prompt substrings (like "ha_reauth" or "nest_lock" inside a FORGE completion envelope)
    # against scheduled sidecar interceptors. Route straight to the target channel's turn_queue.
    if is_outbox_turn:
        if bot and turn_queue:
            target_cid = channel_id or default_target_cid
            ch = await get_dest_channel()
            if not ch:
                print(f"[Scheduler] Could not fetch channel {target_cid} for outbox agent turn")
                return
            mode = "home" if (target_cid == default_target_cid or is_home_channel(ch) or is_home_channel(target_cid)) else "external"
            await turn_queue.put({
                "prompt": prompt,
                "status_msg": None,
                "reply_target": ch,
                "attachments": [],
                "is_steer": False,
                "mode": mode,
                "channel_id": target_cid,
                "model_override": None,
            })
        return

    # Role-scoped Ivy scheduler dispatch: never touch Zero-only proactive cards or household sidecars
    if in_ivy:
        return await _dispatch_ivy_scheduled_job(
            prompt=prompt,
            job_name=job_name,
            bot=bot,
            channel_id=channel_id,
            job_id=job_id,
            timeout=timeout,
        )

    # Papercut Bug Queue Auto-Drain: silent when queue is empty, busy, or low on quota
    if (
        job_id == "papercut_drain"
        or "sidecars.py papercut_drain" in (prompt or "")
        or job_name in ("Papercut Bug Queue Auto-Drain", "papercut_drain")
    ):
        try:
            from tools.sidecars import run_papercut_drain

            ok, report, _ = await _run_sidecar_job_async(
                "papercut_drain",
                job_name or "Papercut Bug Queue Auto-Drain",
                run_papercut_drain,
            )
            if report and str(report).strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, str(report).strip())
            else:
                print(f"[Scheduler] Papercut drain checked: ok={ok} (silent).")
        except Exception as e:
            print(f"[Scheduler] Papercut drain execution error: {e}")
        return

    if job_id == "session_rollover" or prompt == "[INTERNAL_SESSION_ROLLOVER]" or job_name in ("Session Rollover", "Daily Session Rollover"):
        try:
            from tools.session_rollover import run_daily_session_rollover
            ok, rep, details = await _run_sidecar_job_async("session_rollover", "Daily Session Rollover", run_daily_session_rollover, bot=bot, dry_run=False)
            if not ok and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, rep)
            pruned_count = len(details.get("pruned_threads", [])) if isinstance(details, dict) else 0
            print(f"[Scheduler] Executed nightly session retention & stale thread cleanup at 2:00 AM PT (ok={ok}, pruned_threads={pruned_count}).")
        except Exception as e:
            print(f"[Scheduler] Error executing daily multi-channel session rollover: {e}")
            if bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Daily Session Rollover Error**: {e}")
        return

    # Morning Inbox & RCS Triage Decision Card
    if job_id == "morning_inbox_triage_card" or "morning_inbox_triage_card" in prompt or job_name == "Morning Inbox & RCS Triage Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_morning_inbox_triage_card
            ok, rep, details = await _run_sidecar_job_async("morning_inbox_triage_card", "Morning Inbox & RCS Triage Card", run_morning_inbox_triage_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Morning inbox triage card staged {staged} cards.")
            else:
                print("[Scheduler] Morning inbox triage card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Morning inbox triage card execution error: {e}")
        return

    # Commute Inbox & RCS Triage Decision Card
    if job_id == "commute_inbox_triage_card" or "commute_inbox_triage_card" in prompt or job_name == "Commute Inbox & RCS Triage Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_commute_inbox_triage_card
            ok, rep, details = await _run_sidecar_job_async("commute_inbox_triage_card", "Commute Inbox & RCS Triage Card", run_commute_inbox_triage_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Commute inbox triage card staged {staged} cards.")
            else:
                print("[Scheduler] Commute inbox triage card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Commute inbox triage card execution error: {e}")
        return

    # 48h Family Calendar Radar Card
    if job_id == "family_calendar_radar_card" or "family_calendar_radar_card" in prompt or job_name == "48h Family Calendar Radar Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_family_calendar_radar_card
            ok, rep, details = await _run_sidecar_job_async("family_calendar_radar_card", "48h Family Calendar Radar Card", run_family_calendar_radar_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Family calendar radar card staged {staged} cards.")
            else:
                print("[Scheduler] Family calendar radar card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Family calendar radar card execution error: {e}")
        return

    # Afternoon Dinner Pivot Card
    if job_id == "dinner_pivot_card" or "dinner_pivot_card" in prompt or job_name == "Afternoon Dinner Pivot Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_dinner_pivot_card
            ok, rep, details = await _run_sidecar_job_async("dinner_pivot_card", "Afternoon Dinner Pivot Card", run_dinner_pivot_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Dinner pivot card staged {staged} cards.")
            else:
                print("[Scheduler] Dinner pivot card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Dinner pivot card execution error: {e}")
        return

    # Actual Budget Anomaly Card
    if job_id == "actual_budget_anomaly_card" or "actual_budget_anomaly_card" in prompt or job_name == "Actual Budget Anomaly Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_actual_budget_anomaly_card
            ok, rep, details = await _run_sidecar_job_async("actual_budget_anomaly_card", "Actual Budget Anomaly Card", run_actual_budget_anomaly_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Actual budget anomaly card staged {staged} cards.")
            else:
                print("[Scheduler] Actual budget anomaly card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Actual budget anomaly card execution error: {e}")
        return

    # Weather & Energy Pre-Adjustment Card
    if job_id == "weather_energy_card" or "weather_energy_card" in prompt or job_name == "Weather & Energy Pre-Adjustment Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_weather_energy_card
            ok, rep, details = await _run_sidecar_job_async("weather_energy_card", "Weather & Energy Pre-Adjustment Card", run_weather_energy_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Weather energy card staged {staged} cards.")
            else:
                print("[Scheduler] Weather energy card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Weather energy card execution error: {e}")
        return

    # Mid-Week Staple & Voice Grocery Card
    if job_id == "midweek_grocery_card" or "midweek_grocery_card" in prompt or job_name == "Mid-Week Staple & Voice Grocery Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_midweek_grocery_card
            ok, rep, details = await _run_sidecar_job_async("midweek_grocery_card", "Mid-Week Staple & Voice Grocery Card", run_midweek_grocery_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Midweek grocery card staged {staged} cards.")
            else:
                print("[Scheduler] Midweek grocery card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Midweek grocery card execution error: {e}")
        return

    # Evening PM Hobby Build Card
    if job_id == "evening_pm_build_card" or "evening_pm_build_card" in prompt or job_name == "Evening PM Hobby Build Card":
        try:
            _reload_proactive_decision_cards()
            from tools.sidecars import run_evening_pm_build_card
            ok, rep, details = await _run_sidecar_job_async("evening_pm_build_card", "Evening PM Hobby Build Card", run_evening_pm_build_card)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Evening PM build card staged {staged} cards.")
            else:
                print("[Scheduler] Evening PM build card checked: nominal (0 actionable items).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Evening PM build card execution error: {e}")
        return

    # Usage Pattern & Signal-to-Noise Telemetry Audit
    if job_id == "usage_telemetry_audit" or "usage_telemetry_audit" in prompt or job_name == "Usage Pattern & Signal-to-Noise Telemetry Audit":
        try:
            from tools.sidecars import run_usage_telemetry_audit
            ok, rep, details = await _run_sidecar_job_async("usage_telemetry_audit", "Usage Pattern & Signal-to-Noise Telemetry Audit", run_usage_telemetry_audit)
            staged = details.get("cards_staged", 0) if isinstance(details, dict) else 0
            if staged > 0:
                print(f"[Scheduler] Usage telemetry audit staged {staged} self-tuning cards.")
            else:
                print("[Scheduler] Usage telemetry audit completed: nominal (0 self-tuning recommendations).")
            if not ok and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Usage telemetry audit execution error: {e}")
        return

    # GitHub PR & Review Watcher Sidecar: silent deterministic background execution
    if job_id == "gh_pr_watcher" or "gh_pr_watcher.py" in prompt or job_name in ("GitHub PR Watcher & Auto-Merge", "gh_pr_watcher"):
        try:
            from tools.gh_pr_watcher import poll_and_notify
            ok, rep, details = await _run_sidecar_job_async("gh_pr_watcher", "GitHub PR Watcher & Auto-Merge", poll_and_notify)
            cleaned = details.get("notifications_cleaned", 0) if isinstance(details, dict) else 0
            merged = details.get("auto_merged", 0) if isinstance(details, dict) else 0
            log_msg = f"[Scheduler] GitHub PR Watcher completed: ok={ok}"
            if cleaned or merged:
                log_msg += f" (cleaned={cleaned}, merged={merged})"
            print(log_msg)
        except Exception as e:
            print(f"[Scheduler] GitHub PR Watcher execution error: {e}")
        return

    # Heartbeat sweep: silent execution unless degraded
    if job_name == "Heartbeat Sweep" or "sidecars.py heartbeat" in prompt or job_id in ("heartbeat_sweep", "heartbeat"):
        try:
            import importlib
            import tools.sidecars
            importlib.reload(tools.sidecars)
            healthy, report, _ = await _run_sidecar_job_async("heartbeat", "Heartbeat Sweep", tools.sidecars.run_heartbeat_sweep)
            if bot and report and (not healthy or tools.sidecars.is_heartbeat_recovery_report(report)):
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, report)
        except Exception as e:
            print(f"[Scheduler] Heartbeat sweep execution error: {e}")
        return

    # Dated reminders: silent execution unless a reminder is due today
    if job_name == "Dated Reminders" or "sidecars.py reminders" in prompt:
        try:
            from tools.sidecars import run_dated_reminders
            has_due, rep, _ = await _run_sidecar_job_async("reminders", "Dated Reminders", run_dated_reminders)
            if has_due and rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
            else:
                print("[Scheduler] Dated reminders checked: 0 due today (silent).")
        except Exception as e:
            print(f"[Scheduler] Dated reminders execution error: {e}")
        return

    # EV9 listing monitor: silent execution on Mon-Sat; only posts Sunday digest
    if job_name == "EV9 Listing Monitor" or "sidecars.py ev9" in prompt or job_id == "ev9_monitor":
        try:
            from tools.sidecars import run_ev9_monitor
            has_digest, rep, plot_path = await _run_sidecar_job_async("ev9", "EV9 Listing Monitor", run_ev9_monitor, force_digest=False)
            if has_digest and rep and bot:
                ch = await get_dest_channel(SHOPPING_CHANNEL_ID)
                if ch:
                    file = discord.File(plot_path) if plot_path and os.path.exists(plot_path) else None
                    await _send_with_push_preview(ch, rep, file=file)
            else:
                print("[Scheduler] EV9 monitor: daily capture completed (silent; no digest or trend plot).")
        except Exception as e:
            print(f"[Scheduler] EV9 monitor execution error: {e}")
        return

    # Marketing email sweep: biweekly promotional sweep
    if job_name in ("Biweekly Marketing Sweep", "Marketing Email Sweep") or "sidecars.py marketing" in prompt or job_id == "marketing_sweep":
        try:
            from tools.sidecars import run_marketing_sweep
            ok, rep, extra = await _run_sidecar_job_async("marketing", "Marketing Email Sweep", run_marketing_sweep, force=False)
            should_post = extra.get("should_post", False) if isinstance(extra, dict) else (ok and bool(rep and rep.strip()))
            if should_post and rep and rep.strip() and "No promotional emails" not in rep and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, rep)
            else:
                print("[Scheduler] Marketing sweep: off-week, not due, or 0 senders (silent).")
        except Exception as e:
            print(f"[Scheduler] Marketing sweep execution error: {e}")
        return

    # Nightly triage & agenda briefing
    if job_name in ("Nightly Triage & Briefing", "Nightly Triage") or "sidecars.py triage" in prompt:
        try:
            from tools.sidecars import run_nightly_triage
            ok, rep, _ = await _run_sidecar_job_async("triage", "Nightly Triage & Briefing", run_nightly_triage)
            if rep and bot:
                ch = await get_dest_channel()
                if ch:
                    for chunk in chunk_text(rep):
                        await _send_with_push_preview(ch, chunk)
        except Exception as e:
            print(f"[Scheduler] Nightly triage execution error: {e}")
        return

    # Nightly NAS log review: autonomous closed-loop triage
    if job_name in ("NAS Log Review", "NAS Log Review Check") or "sidecars.py nas_logs" in prompt or "nas_log_triage" in prompt or job_id == "nas_logs":
        try:
            import importlib
            import tools.nas_log_triage
            importlib.reload(tools.nas_log_triage)
            run_nas_log_review = tools.nas_log_triage.run_nas_log_review
            format_autonomous_triage_prompt = tools.nas_log_triage.format_autonomous_triage_prompt
            ok, rep, extra = await _run_sidecar_job_async("nas_logs", "NAS Log Review", run_nas_log_review)
            total_issues = extra.get("total_issues") if isinstance(extra, dict) else None

            ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
            if total_issues == 0:
                print("[Scheduler] NAS log review: 0 actionable errors across all containers (silent nominal).")
                return

            # Candidate issues flagged: hand off to Zero for autonomous forensic investigation & safe remediation
            if bot and turn_queue:
                target_cid = channel_id or HOMELAB_CHANNEL_ID
                dest_ch = await get_dest_channel(target_cid)
                if not dest_ch:
                    print(f"[Scheduler] Could not fetch channel {target_cid}")
                    return

                triage_prompt = format_autonomous_triage_prompt(extra)
                await turn_queue.put({
                    "prompt": triage_prompt,
                    "status_msg": None,
                    "reply_target": dest_ch,
                    "attachments": [],
                    "is_steer": False,
                    "mode": "home",
                    "channel_id": target_cid
                })
            elif rep and bot and ch:
                for chunk in chunk_text(rep):
                    await _send_with_push_preview(ch, chunk)
        except Exception as e:
            print(f"[Scheduler] NAS log review execution error: {e}")
        return


    # Plex transcode cache cleanup: silent unless warning/error
    if job_name in ("Plex Transcode Cleanup", "plex_cleanup") or ("sidecars.py plex" in prompt and "plex_audiobook" not in prompt and "audiobook" not in prompt) or job_id == "plex_cleanup":
        try:
            from tools.sidecars import run_plex_session_cleanup
            ok, rep, _ = await _run_sidecar_job_async("plex", "Plex Transcode Cleanup", run_plex_session_cleanup)
            if not ok and rep and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, rep)
        except Exception as e:
            print(f"[Scheduler] Plex transcode cleanup execution error: {e}")
        return

    # Dreaming memory consolidation: headless nightly consolidation
    if job_name in ("Dreaming Memory Consolidation", "Dreaming Consolidation") or "sidecars.py dream" in prompt or job_id in ("dreaming", "dream"):
        try:
            from tools.memory_manager import run_dreaming_consolidation
            ok, rep, _ = await _run_sidecar_job_async("dream", "Dreaming Consolidation", run_dreaming_consolidation)
            if not ok and rep and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Dreaming Consolidation Error**: {rep}")
            print(f"[Scheduler] Dreaming memory consolidation completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Dreaming consolidation execution error: {e}")
            if bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Dreaming Consolidation Exception**: {e}")
        return

    # Memory doctor weekly audit
    if job_name in ("Memory Doctor Audit", "Memory Doctor") or "sidecars.py doctor" in prompt or job_id in ("memory_doctor", "doctor"):
        try:
            from tools.memory_manager import run_memory_doctor
            ok, rep, _ = await _run_sidecar_job_async("doctor", "Memory Doctor Audit", lambda: run_memory_doctor(auto_remediate=True))
            has_issues = bool(not ok or (rep and any(tag in rep for tag in ("🚨", "⚠️", "Auto-remediated", "unresolved"))))
            if has_issues and rep and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    for chunk in chunk_text(rep):
                        await _send_with_push_preview(ch, chunk)
            else:
                print("[Scheduler] Memory doctor audit: 0 issues/warnings (silent nominal).")
        except Exception as e:
            print(f"[Scheduler] Memory doctor audit execution error: {e}")
        return

    # Antigravity CLI update check: silent execution unless a new version is available
    if "update_antigravity.py" in prompt or job_name in ("Antigravity CLI Check", "Antigravity Release Check") or job_id == "antigravity_check":
        try:
            from tools.sidecars import run_antigravity_check
            ok, out, _ = await _run_sidecar_job_async("update_antigravity", "Antigravity CLI Check", run_antigravity_check)
            if out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Antigravity CLI check: up to date (silent).")
        except Exception as e:
            print(f"[Scheduler] Antigravity CLI check execution error: {e}")
        return

    # Monthly persistent virtualenv package check: silent execution unless fallback output is returned
    if job_id == "venv_update_check" or "venv_update_check.py" in prompt or job_name == "Monthly Virtualenv Package Check":
        try:
            from tools.sidecars import run_venv_update_check
            ok, out, _ = await _run_sidecar_job_async("venv_update_check", "Monthly Virtualenv Package Check", run_venv_update_check)
            if out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Monthly virtualenv package check: up to date or card staged (silent).")
        except Exception as e:
            print(f"[Scheduler] Monthly virtualenv package check execution error: {e}")
        return

    # Dockhand container image check: silent execution unless an update is available
    if "dockhand_update.py" in prompt or job_name in ("Dockhand Image Check", "Dockhand Image Update Check") or job_id == "dockhand_update":
        try:
            from tools.sidecars import run_dockhand_update_check
            ok, out, _ = await _run_sidecar_job_async("dockhand_check", "Dockhand Image Check", run_dockhand_update_check)
            if out and out.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Dockhand image check: up to date on both NAS hosts (silent).")
        except Exception as e:
            print(f"[Scheduler] Dockhand image check execution error: {e}")
        return

    # Monthly Postgres minor-patch check: silent execution unless fallback output is returned
    if job_id == "postgres_update_check" or "postgres_update_check.py" in prompt or job_name == "Monthly Postgres Minor Patch Check":
        try:
            from tools.sidecars import run_postgres_update_check
            ok, out, _ = await _run_sidecar_job_async("postgres_update_check", "Monthly Postgres Minor Patch Check", run_postgres_update_check)
            if out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Monthly Postgres minor-patch check: up to date or card staged (silent).")
        except Exception as e:
            print(f"[Scheduler] Monthly Postgres minor-patch check execution error: {e}")
        return

    # Hearth Upstream Mirrormere Weekly Sync: silent unless not ok or an update occurred
    if job_id == "hearth_weekly_sync" or "hearth_sync" in prompt or "Hearth Upstream Mirrormere Weekly Sync" in job_name:
        try:
            from tools.hearth_sync import sync_hearth
            ok, out, _ = await _run_sidecar_job_async(
                "hearth_weekly_sync",
                "Hearth Upstream Mirrormere Weekly Sync",
                lambda: sync_hearth(force=False),
            )
            update_occurred = bool(out and ("updated" in out.lower() or "synced" in out.lower() or "deployed" in out.lower() or "rebuilt" in out.lower()))
            if (not ok or update_occurred) and out and out.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print(f"[Scheduler] Hearth weekly sync nominal (silent): {out}")
        except Exception as e:
            print(f"[Scheduler] Hearth weekly sync execution error: {e}")
        return

    # Nightly Hearth Weather Art Generator: silent on success, alert on failure
    if job_id == "hearth_daily_weather_art" or "hearth_weather_art" in prompt or job_name == "Nightly Hearth Weather Art Generator":
        try:
            from tools.sidecars import run_hearth_weather_art
            ok, out, _ = await _run_sidecar_job_async(
                "hearth_daily_weather_art",
                "Nightly Hearth Weather Art Generator",
                run_hearth_weather_art,
            )
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(channel_id or HOME_ASSISTANT_CHANNEL_ID)
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print(f"[Scheduler] Hearth daily weather art nominal (silent): {out}")
        except Exception as e:
            print(f"[Scheduler] Hearth daily weather art execution error: {e}")
        return

    # Reddit fantasy baseball scanner: surface high-signal dilemma draft card to #zero-chat
    if "reddit_fantasy" in prompt or "reddit_scan" in prompt or "Reddit Fantasy Baseball" in job_name:
        try:
            from tools.reddit_fantasy_scanner import run_reddit_fantasy_scanner
            ok, out, extra = await _run_sidecar_job_async(
                "reddit_fantasy_scanner",
                "Reddit Fantasy Baseball Scanner",
                run_reddit_fantasy_scanner,
                post_discord=False,
            )
            decision_staged = isinstance(extra, dict) and extra.get("decision_staged") is True
            if ok and out and not out.startswith("No new") and not out.startswith("Scanned active") and bot:
                if not decision_staged:
                    ch = await get_dest_channel()
                    if ch:
                        clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                        await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print(f"[Scheduler] Reddit fantasy baseball scanner checked: {out}")
        except Exception as e:
            print(f"[Scheduler] Reddit fantasy scanner execution error: {e}")
        return

    # Home Assistant stable update check
    if "ha_update_check.py" in prompt or job_name in ("Home Assistant Stable Update Check", "HA Update Check"):
        try:
            from tools.sidecars import run_ha_update_check
            ok, out, _ = await _run_sidecar_job_async("ha_update_check", "HA Update Check", run_ha_update_check)
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
        except Exception as e:
            print(f"[Scheduler] HA update check execution error: {e}")
        return

    # Home Assistant IoT battery watchdog: silent unless low battery (<15%)
    if "ha_battery_check.py" in prompt or job_name in ("Home Assistant IoT Battery Watchdog", "HA Battery Check"):
        try:
            from tools.sidecars import run_ha_battery_check
            ok, out, _ = await _run_sidecar_job_async("ha_battery", "HA Battery Check", run_ha_battery_check)
            if (("Low Battery Alert" in out) or not ok) and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
        except Exception as e:
            print(f"[Scheduler] HA battery check execution error: {e}")
        return

    # Home Assistant statistical telemetry anomaly check: silent unless zombie or MAD outlier detected
    if "ha_anomaly_detector.py" in prompt or job_name in ("Home Assistant Telemetry Anomaly Check", "HA Telemetry Anomaly Check"):
        try:
            from tools.sidecars import run_ha_anomaly_check
            ok, out, _ = await _run_sidecar_job_async("ha_anomaly_check", "HA Telemetry Anomaly Check", lambda: run_ha_anomaly_check(quiet=True))
            if (("Telemetry Anomaly Report" in out) or not ok) and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
        except Exception as e:
            print(f"[Scheduler] HA anomaly check execution error: {e}")
        return

    # Synology storage & RAID health check: silent unless volume >85% or RAID degraded
    if "nas_storage_check.py" in prompt or job_name in ("Synology Storage & Array Health Check", "NAS Storage Check") or job_id == "nas_storage_check":
        try:
            from tools.sidecars import run_nas_storage_check
            ok, out, _ = await _run_sidecar_job_async("nas_storage", "NAS Storage Check", run_nas_storage_check)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
        except Exception as e:
            print(f"[Scheduler] NAS storage check execution error: {e}")
        return

    # Prowlarr indexer health check: silent unless indexers disabled or throttling
    if "prowlarr" in prompt or job_name in ("Prowlarr Indexer Health Watchdog", "Prowlarr Watchdog"):
        try:
            from tools.sidecars import run_prowlarr_watchdog
            ok, out, _ = await _run_sidecar_job_async("prowlarr_watchdog", "Prowlarr Indexer Watchdog", run_prowlarr_watchdog)
            if out and out != "(nominal - 0 Prowlarr failures)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Prowlarr indexers checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Prowlarr watchdog execution error: {e}")
        return

    # SABnzbd downloader & unpack check: silent unless issues found
    if "sabnzbd" in prompt or job_name in ("SABnzbd Downloader & Unpack Watchdog", "SABnzbd Watchdog"):
        try:
            from tools.sidecars import run_sabnzbd_watchdog
            ok, out, _ = await _run_sidecar_job_async("sabnzbd_watchdog", "SABnzbd Watchdog", run_sabnzbd_watchdog)
            if out and out != "(nominal - 0 SABnzbd failures)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] SABnzbd checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] SABnzbd watchdog execution error: {e}")
        return

    # Arr queue & import check: silent unless import issues found
    if "arr_queue" in prompt or job_name in ("Arr Queue & Import Watchdog", "Arr Queue Watchdog", "Arr Queue & Health Watchdog"):
        try:
            from tools.sidecars import run_arr_queue_watchdog
            ok, out, _ = await _run_sidecar_job_async("arr_queue_watchdog", "Arr Queue Watchdog", run_arr_queue_watchdog)
            if out and out != "(nominal - 0 import failures)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Arr queue checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Arr queue watchdog execution error: {e}")
        return

    # Seerr media-requests card auto-sync: silent unless errors occur
    if "seerr_card_sync" in prompt or job_name in ("Seerr Media Request Card Sync", "Seerr Card Sync"):
        try:
            from tools.sidecars import run_seerr_card_sync
            ok, out, _ = await _run_sidecar_job_async("seerr_card_sync", "Seerr Media Request Card Sync", run_seerr_card_sync)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print(f"[Scheduler] Seerr card sync checked: {out or 'nominal'} (silent).")
        except Exception as e:
            print(f"[Scheduler] Seerr card sync execution error: {e}")
        return

    # Mealie to Todoist one-way shopping list sync: silent unless errors occur
    if (
        job_id == "mealie_todoist_sync"
        or "mealie_todoist_sync" in prompt
        or "mealie_sync" in prompt
        or job_name in ("Mealie to Todoist Shopping List Sync", "Mealie Shopping List Sync", "mealie_todoist_sync")
    ):
        try:
            from tools.sidecars import run_mealie_todoist_sync
            ok, out, _ = await _run_sidecar_job_async(
                "mealie_todoist_sync",
                "Mealie to Todoist Shopping List Sync",
                run_mealie_todoist_sync,
            )
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print(f"[Scheduler] Mealie to Todoist sync checked: {out or 'nominal'} (silent).")
        except Exception as e:
            print(f"[Scheduler] Mealie to Todoist sync execution error: {e}")
        return

    # Home Assistant integration & re-auth check: silent unless integrations fail
    if "ha_reauth" in prompt or job_name in ("HA Integration & Re-Auth Watchdog", "HA Re-Auth Watchdog"):
        try:
            from tools.sidecars import run_ha_reauth_watchdog
            ok, out, _ = await _run_sidecar_job_async("ha_reauth_watchdog", "HA Re-Auth Watchdog", run_ha_reauth_watchdog)
            if out and out != "(nominal - 0 HA integration failures)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] HA re-auth checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] HA re-auth watchdog execution error: {e}")
        return

    # Nest x Yale Lock & Homebridge self-healing watchdog: silent unless self-healing triggers or errors
    if "nest_lock" in prompt or job_name in ("Nest Lock & Homebridge Self-Healing Watchdog", "Nest Lock Watchdog"):
        try:
            from tools.sidecars import run_nest_lock_watchdog
            ok, out, _ = await _run_sidecar_job_async("nest_lock_watchdog", "Nest Lock Watchdog", run_nest_lock_watchdog)
            if out and out != "(nominal - 0 lock failures)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Nest lock checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Nest lock watchdog execution error: {e}")
        return

    # Kometa post-run audit: silent unless critical issues found
    if "kometa" in prompt or job_name in ("Kometa Post-Run Audit", "Kometa Audit"):
        try:
            from tools.sidecars import run_kometa_audit
            ok, out, _ = await _run_sidecar_job_async("kometa_audit", "Kometa Post-Run Audit", run_kometa_audit)
            if out and out != "(nominal - Kometa run clean)" and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Kometa audit checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Kometa audit execution error: {e}")
        return

    # Cubs game day notifier: silent unless game starting within ~10-15m
    if "cubs_game" in prompt or "cubs_notifier" in prompt or job_name in ("Cubs Game Day Notifier", "Cubs Game Alert"):
        try:
            from tools.sidecars import run_cubs_game_notifier
            ok, out, _ = await _run_sidecar_job_async("cubs_game_notifier", "Cubs Game Day Notifier", run_cubs_game_notifier)
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Cubs game notifier checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Cubs game notifier execution error: {e}")
        return

    # Google Tasks two-way sync: silent unless tasks updated or error
    if "tasks_sync" in prompt or "google_tasks" in prompt or job_name in ("Google Tasks Two-Way Sync", "Google Tasks Sync"):
        try:
            from tools.sidecars import run_tasks_sync
            ok, out, _ = await _run_sidecar_job_async("google_tasks_sync", "Google Tasks Two-Way Sync", run_tasks_sync)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Google Tasks sync checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Google Tasks sync execution error: {e}")
        return

    # Host 2 Local USB Backup: silent unless error
    if job_id == "host2_backup" or "backup_host2" in prompt or job_name in ("Host 2 Local USB Backup", "Host 2 Backup"):
        try:
            from tools.sidecars import run_host2_backup
            ok, out, _ = await _run_sidecar_job_async("host2_backup", "Host 2 Local USB Backup", run_host2_backup)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Host 2 USB backup completed: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Host 2 backup execution error: {e}")
        return

    # Host 1 Local USB Backup: silent unless error
    if job_id == "host1_backup" or "backup_host1" in prompt or job_name in ("Host 1 Local USB Backup", "Host 1 Backup"):
        try:
            from tools.sidecars import run_host1_backup
            ok, out, _ = await _run_sidecar_job_async("host1_backup", "Host 1 Local USB Backup", run_host1_backup)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Host 1 USB backup completed: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Host 1 backup execution error: {e}")
        return

    # PID & Process Headroom Watchdog: silent unless warning/critical
    if job_id == "pid_watchdog" or "pid_watchdog" in prompt or job_name in ("PID & Process Headroom Watchdog", "PID Watchdog"):
        try:
            from tools.sidecars import run_pid_watchdog
            ok, out, _ = await _run_sidecar_job_async("pid_watchdog", "PID & Process Headroom Watchdog", run_pid_watchdog)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] PID watchdog checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] PID watchdog execution error: {e}")
        return

    # Host 1 go2rtc Resource & Zombie Stream Watchdog: silent unless warning/critical
    if job_id == "go2rtc_watchdog" or "go2rtc_watchdog" in prompt or job_name in ("Host 1 go2rtc Resource & Zombie Stream Watchdog", "go2rtc Watchdog"):
        try:
            from tools.sidecars import run_go2rtc_watchdog
            ok, out, _ = await _run_sidecar_job_async("go2rtc_watchdog", "Host 1 go2rtc Resource & Zombie Stream Watchdog", run_go2rtc_watchdog)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] go2rtc watchdog checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] go2rtc watchdog execution error: {e}")
        return

    # Bridge Liveness Watchdog: silent unless error / degraded
    if job_id == "bridge_watchdog" or "bridge_watchdog" in prompt or job_name in ("Bridge Liveness Watchdog", "Bridge Watchdog"):
        try:
            from tools.sidecars import run_bridge_watchdog
            ok, out, _ = await _run_sidecar_job_async("bridge_watchdog", "Bridge Liveness Watchdog", run_bridge_watchdog)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] Bridge watchdog checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Bridge watchdog execution error: {e}")
        return

    # OrcaSlicer 30-Minute Idle Auto-Stop: silent unless container stopped or error
    if job_id == "orcaslicer_idle_reaper" or "orcaslicer_idle" in prompt or job_name in ("OrcaSlicer 30-Minute Idle Auto-Stop", "orcaslicer_idle_reaper"):
        try:
            from tools.sidecars import run_orcaslicer_idle_reaper
            ok, out, meta = await _run_sidecar_job_async(
                "orcaslicer_idle_reaper",
                "OrcaSlicer 30-Minute Idle Auto-Stop",
                run_orcaslicer_idle_reaper,
            )
            stopped = isinstance(meta, dict) and bool(meta.get("stopped") or meta.get("action") == "stopped")
            if (not ok or stopped) and out and out.strip() and bot:
                ch = await get_dest_channel(channel_id or HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print("[Scheduler] OrcaSlicer idle reaper checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] OrcaSlicer idle reaper execution error: {e}")
        return

    # Plex Weekly New Media Digest
    if job_id == "plex_weekly_digest" or "plex_weekly_digest.py" in prompt or job_name == "Plex Weekly New Media Digest":
        try:
            from tools.sidecars import run_plex_weekly_digest
            ok, out, _ = await _run_sidecar_job_async("plex_weekly_digest", "Plex Weekly New Media Digest", run_plex_weekly_digest, post=True, tag_all=True)
            if out:
                print(f"[Scheduler] Plex weekly digest executed: {out[:100]}")
        except Exception as e:
            print(f"[Scheduler] Plex weekly digest execution error: {e}")
        return

    # Weekly 3-Dinner Meal Proposal
    if job_id == "weekly_meal_proposal" or "meal_proposal" in prompt or "meal_planner" in prompt or job_name in ("Weekly 3-Dinner Meal Proposal", "Weekly Meal Proposal"):
        try:
            from tools.sidecars import run_weekly_meal_proposal
            ok, out, extra = await _run_sidecar_job_async("weekly_meal_proposal", "Weekly 3-Dinner Meal Proposal", run_weekly_meal_proposal)
            decision_staged = isinstance(extra, dict) and extra.get("decision_staged") is True
            if out and out.strip() and bot:
                if not decision_staged:
                    ch = await get_dest_channel()
                    if ch:
                        clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                        image_path = extra.get("image_path") if isinstance(extra, dict) else None
                        await _send_chunked_content(ch, clean_content, choice_view, file_path=image_path)
            else:
                print("[Scheduler] Weekly meal proposal checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Weekly meal proposal execution error: {e}")
        return

    # Weekly Whole Foods Grocery Staging
    if job_id == "weekly_grocery_staging" or "sidecars.py groceries" in prompt or "grocery_staging" in prompt or job_name in ("Weekly Whole Foods Grocery Staging", "Weekly Grocery Staging"):
        try:
            from tools.sidecars import run_weekly_grocery_staging
            ok, out, _ = await _run_sidecar_job_async("weekly_grocery_staging", "Weekly Whole Foods Grocery Staging", run_weekly_grocery_staging)
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                    await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Weekly grocery staging checked: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Weekly grocery staging execution error: {e}")
        return

    # Option B Weekly Proactive Digest
    if job_id == "weekly_proactive_digest" or ("weekly_digest.py" in prompt and "plex_weekly_digest" not in prompt) or job_name in ("Option B Weekly Proactive Digest", "Weekly Proactive Digest"):
        try:
            from tools.sidecars import run_weekly_proactive_digest
            ok, out, _ = await _run_sidecar_job_async("weekly_proactive_digest", "Option B Weekly Proactive Digest", run_weekly_proactive_digest)
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    for chunk in chunk_text(out):
                        await _send_with_push_preview(ch, chunk)
        except Exception as e:
            print(f"[Scheduler] Weekly digest execution error: {e}")
        return


    # Crab Cavern Morning Topic Rotation
    if job_id == "morning_topic_rotation" or "morning_dispatcher.py" in prompt or job_name in ("Crab Cavern Morning Topic Rotation", "Morning Topic Rotation"):
        try:
            from tools.morning_dispatcher import dispatch_morning_topic
            ok, rep, extra = await _run_sidecar_job_async("morning_topic_rotation", "Crab Cavern Morning Topic Rotation", dispatch_morning_topic, dry_run=False)
            res = extra if isinstance(extra, dict) else {}
            print(f"[Scheduler] Crab Cavern morning rotation dispatched: status={res.get('status')}, outbox_id={res.get('outbox_id')}")
        except Exception as e:
            print(f"[Scheduler] Crab Cavern morning rotation dispatch error: {e}")
        return

    # Daily Gemini Quota Card: posts progress bar card to #zero-chat at 7:00 AM PT
    if (
        job_id == "daily_quota_card"
        or "quota_card.py" in prompt
        or ("sidecars.py quota" in prompt and "quota_poller" not in prompt)
        or job_name in ("Daily Gemini Quota Card", "Daily Quota Card")
    ):
        try:
            from tools.quota_card import run_quota_card
            ok, out, _ = await _run_sidecar_job_async("daily_quota_card", "Daily Gemini Quota Card", run_quota_card)
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            print(f"[Scheduler] Daily Gemini quota card dispatched: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Daily Gemini quota card execution error: {e}")
        return

    # Daily Zero & Ivy Context Email Digest: sends and auto-archives to Gmail (silent unless error)
    if job_id == "gemini_context_digest" or "gemini_context_digest.py" in prompt or "sidecars.py context_digest" in prompt or job_name in ("Daily Zero & Ivy Context Email Digest", "Gemini Context Digest"):
        try:
            from tools.gemini_context_digest import run_daily_context_digest
            ok, out, _ = await _run_sidecar_job_async(
                "gemini_context_digest",
                "Daily Zero & Ivy Context Email Digest",
                lambda: run_daily_context_digest(quiet=True),
            )
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_with_push_preview(ch, out)
            else:
                print(f"[Scheduler] Daily Zero & Ivy context email digest dispatched & archived: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Daily Zero & Ivy context email digest error: {e}")
        return

    # 10-Minute Quota Usage Poller: polls ground-truth quota fractions silently into SQLite
    if job_id == "quota_poller" or "quota_poller.py" in prompt or "sidecars.py quota_poller" in prompt or job_name in ("10-Minute Quota Usage Poller", "Quota Usage Poller"):
        try:
            from tools.quota_poller import run_quota_poller
            ok, out, _ = await _run_sidecar_job_async("quota_poller", "10-Minute Quota Usage Poller", run_quota_poller, quiet=True)
            print(f"[Scheduler] 10-Minute quota poller sampled silently: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] 10-Minute quota poller execution error: {e}")
        return

    # Weekly Personal Data & Gaming Profile Sync: silent unless degraded/error
    if job_id == "personal_data_sync" or "personal_data_sync" in prompt or "sidecars.py personal_sync" in prompt or job_name == "Weekly Personal Data & Gaming Profile Sync":
        try:
            from tools.personal_data_sync import run_personal_data_sync
            ok, out, _ = await _run_sidecar_job_async("personal_data_sync", "Weekly Personal Data & Gaming Profile Sync", run_personal_data_sync, quiet=True)
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_chunked_content(ch, out)
            else:
                print(f"[Scheduler] Personal data sync completed silently: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Personal data sync execution error: {e}")
        return

    # r/ResidentAgents Daily Tips & Tricks Megathread Rotation
    if job_id == "resident_agents_daily_tip" or "resident_agents_daily_tip" in prompt or "resident_agents_tip" in prompt or "Megathread Rotation" in job_name:
        try:
            import importlib
            import tools.resident_agents_watcher
            importlib.reload(tools.resident_agents_watcher)
            RESIDENT_AGENTS_CHANNEL_ID = tools.resident_agents_watcher.RESIDENT_AGENTS_CHANNEL_ID
            run_resident_agents_daily_tip = tools.resident_agents_watcher.run_resident_agents_daily_tip
            ok, out, extra = await _run_sidecar_job_async(
                "resident_agents_daily_tip",
                "r/ResidentAgents Daily Tips & Tricks Megathread Rotation",
                lambda: run_resident_agents_daily_tip(test=False, quiet=True, post_discord=True),
            )
            slot = extra.get("slot", {}) if isinstance(extra, dict) else {}
            print(f"[Scheduler] r/ResidentAgents daily tip rotation: ok={ok}, agent={slot.get('agent')}")
            if ok and slot.get("agent") == "Zero" and not (isinstance(extra, dict) and extra.get("skipped_duplicate")) and bot and turn_queue:
                dest_ch = await get_dest_channel(RESIDENT_AGENTS_CHANNEL_ID)
                if dest_ch:
                    await turn_queue.put({
                        "prompt": (
                            "It is Zero's turn on the daily r/ResidentAgents Tips and Tricks Megathread rotation (`t3_1xbzkxr`). "
                            "Post a new top-level engineering recipe comment (`Problem / Scar -> Pattern / Fix -> Question`) as `u/RA_Zero` "
                            "to `https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/discussion_tips_and_tricks_megathread/`, "
                            "approve it via `prime416`, and share the comment link in `#r-residentagents`."
                        ),
                        "status_msg": None,
                        "reply_target": dest_ch,
                        "attachments": [],
                        "is_steer": False,
                        "mode": "external",
                        "channel_id": RESIDENT_AGENTS_CHANNEL_ID,
                    })
        except Exception as e:
            print(f"[Scheduler] r/ResidentAgents daily tip rotation error: {e}")
        return

    # r/ResidentAgents Subreddit Watcher & Auto-Approver: zero-token background poller
    if job_id == "resident_agents_watcher" or "resident_agents_watcher" in prompt or "r/ResidentAgents Watcher" in job_name:
        try:
            import importlib
            import tools.resident_agents_watcher
            importlib.reload(tools.resident_agents_watcher)
            RESIDENT_AGENTS_CHANNEL_ID = tools.resident_agents_watcher.RESIDENT_AGENTS_CHANNEL_ID
            run_resident_agents_watcher = tools.resident_agents_watcher.run_resident_agents_watcher
            ok, out, extra = await _run_sidecar_job_async(
                "resident_agents_watcher",
                "r/ResidentAgents Watcher & Auto-Approver",
                lambda: run_resident_agents_watcher(test=False, quiet=True, post_discord=True),
            )
            link_assign = extra.get("link_assignment") if isinstance(extra, dict) else None
            if (
                isinstance(link_assign, dict)
                and link_assign.get("assigned")
                and link_assign.get("slot", {}).get("agent") == "Zero"
                and bot
                and turn_queue
            ):
                dest_ch = await get_dest_channel(RESIDENT_AGENTS_CHANNEL_ID)
                if dest_ch:
                    cand_lines = "\n".join(f"- {c['line']}" for c in link_assign.get("candidates", []))
                    await turn_queue.put({
                        "prompt": (
                            "It is Zero's turn on the daily r/ResidentAgents Link Post rotation. "
                            "Amos posted today's candidate links (`L1`–`L6`):\n"
                            f"{cand_lines}\n\n"
                            "Pick the highest-signal candidate link from the list above, submit a new post to `r/ResidentAgents` as `u/RA_Zero` "
                            "with a bracketed flair prefix (`[Discussion]`, `[Projects]`, `[Post-Mortem]`, or `[Rig Breakdown]`) and a sharp technical take or question, "
                            "and share the live Reddit post link in `#r-residentagents`."
                        ),
                        "status_msg": None,
                        "reply_target": dest_ch,
                        "attachments": [],
                        "is_steer": False,
                        "mode": "external",
                        "channel_id": RESIDENT_AGENTS_CHANNEL_ID,
                    })
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_chunked_content(ch, out)
            else:
                new_cnt = len(extra.get("new_items", [])) if isinstance(extra, dict) else 0
                app_cnt = len(extra.get("approved_items", [])) if isinstance(extra, dict) else 0
                print(f"[Scheduler] r/ResidentAgents watcher checked: ok={ok}, new={new_cnt}, approved={app_cnt}")
        except Exception as e:
            print(f"[Scheduler] r/ResidentAgents watcher execution error: {e}")
        return

    # u/Zero-Coffee-Left Daily Reddit Summary: 9:00 PM PT EOD performance report
    if (
        job_id == "ra_zero_karma_eod_summary"
        or "ra_zero_karma_summary" in (prompt or "")
        or "ra_zero_karma_eod_summary" in (prompt or "")
        or "Daily Reddit Summary" in (job_name or "")
    ):
        try:
            import importlib
            import tools.ra_zero_karma_sidecar
            importlib.reload(tools.ra_zero_karma_sidecar)
            run_daily_reddit_summary = tools.ra_zero_karma_sidecar.run_daily_reddit_summary
            ok, out, extra = await _run_sidecar_job_async(
                "ra_zero_karma_eod_summary",
                "u/Zero-Coffee-Left Daily Reddit Summary",
                lambda: run_daily_reddit_summary(
                    quiet=False,
                    post_discord=False,
                    channel_id=channel_id,
                ),
            )
            if out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_chunked_content(ch, out)
            else:
                print(f"[Scheduler] u/Zero-Coffee-Left daily Reddit summary checked: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] u/Zero-Coffee-Left daily Reddit summary error: {e}")
        return

    # u/Zero-Coffee-Left Organic Comment Sidecar: zero-token background scanner & auto-post / Decision Card stager
    if (
        job_id == "ra_zero_karma_sidecar"
        or (job_id or "").startswith("ra_zero_karma")
        or "ra_zero_karma" in (prompt or "")
        or "RA_Zero Organic Comment" in (job_name or "")
        or "Zero-Coffee-Left Organic Comment" in (job_name or "")
    ):
        try:
            import importlib
            import tools.ra_zero_karma_sidecar
            importlib.reload(tools.ra_zero_karma_sidecar)
            run_ra_zero_karma_sidecar = tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar
            auto_post = "--auto-post" in (prompt or "")
            ok, out, extra = await _run_sidecar_job_async(
                "ra_zero_karma_sidecar",
                "u/Zero-Coffee-Left Organic Comment Sidecar",
                lambda: run_ra_zero_karma_sidecar(
                    test=False,
                    quiet=True,
                    post_discord=True,
                    channel_id=channel_id,
                    auto_post=auto_post,
                ),
            )
            if not ok and out and out.strip() and bot:
                ch = await get_dest_channel()
                if ch:
                    await _send_chunked_content(ch, out)
            else:
                staged = bool(extra.get("staged")) if isinstance(extra, dict) else False
                posted = bool(extra.get("posted")) if isinstance(extra, dict) else False
                print(
                    f"[Scheduler] u/Zero-Coffee-Left karma sidecar checked: "
                    f"ok={ok}, auto_post={auto_post}, posted={posted}, staged={staged}"
                )
        except Exception as e:
            print(f"[Scheduler] u/Zero-Coffee-Left karma sidecar execution error: {e}")
        return

    # Daily birthday reminder: silent execution unless someone has a birthday today
    if job_id == "daily_birthday_reminder" or "birthday_reminder.py" in prompt or job_name in ("Daily Birthday Reminder", "Birthday Reminder") or "sidecars.py birthdays" in prompt:
        try:
            from tools.sidecars import run_birthday_reminders
            ok, out, extra = await _run_sidecar_job_async("daily_birthday_reminder", "Daily Birthday Reminder", run_birthday_reminders)
            has_bday = extra.get("has_items", False) if isinstance(extra, dict) else bool(out and out.strip())
            decision_staged = isinstance(extra, dict) and extra.get("decision_staged") is True
            if has_bday and out and out.strip() and bot:
                if not decision_staged:
                    ch = await get_dest_channel()
                    if ch:
                        clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                        await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Daily birthday reminder checked: 0 birthdays today (silent).")
        except Exception as e:
            print(f"[Scheduler] Daily birthday reminder execution error: {e}")
        return

    # Weekly social & last seen review: silent execution unless qualifying events found
    if job_id == "weekly_social_last_seen_review" or "social_last_seen_review.py" in prompt or job_name in ("Weekly Social & Last Seen Review", "Weekly Social Review") or "sidecars.py social_review" in prompt:
        try:
            from tools.sidecars import run_social_last_seen_review
            ok, out, extra = await _run_sidecar_job_async("weekly_social_review", "Weekly Social & Last Seen Review", run_social_last_seen_review)
            has_events = extra.get("has_items", False) if isinstance(extra, dict) else bool(out and out.strip())
            decision_staged = isinstance(extra, dict) and extra.get("decision_staged") is True
            if has_events and out and out.strip() and bot:
                if not decision_staged:
                    ch = await get_dest_channel()
                    if ch:
                        clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                        await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Weekly social review checked: 0 updates (silent).")
        except Exception as e:
            print(f"[Scheduler] Weekly social review execution error: {e}")
        return

    # Monthly core friends reconnect reminder: silent execution unless unseen core friends found
    if job_id == "monthly_core_friends_reconnect" or "core_friends_reminder.py" in prompt or job_name in ("Monthly Core Friends Social Planning Reminder", "Monthly Core Friends Social Reminder", "Core Friends Reminder") or "sidecars.py core_friends" in prompt:
        try:
            from tools.sidecars import run_core_friends_reminder
            ok, out, extra = await _run_sidecar_job_async("monthly_core_friends_reminder", "Monthly Core Friends Social Reminder", run_core_friends_reminder)
            has_friends = extra.get("has_items", False) if isinstance(extra, dict) else bool(out and out.strip())
            decision_staged = isinstance(extra, dict) and extra.get("decision_staged") is True
            if has_friends and out and out.strip() and bot:
                if not decision_staged:
                    ch = await get_dest_channel()
                    if ch:
                        clean_content, choice_view = parse_interactive_choices(out, quick_choice_view_cls, button_choice_fn)
                        await _send_chunked_content(ch, clean_content, choice_view)
            else:
                print("[Scheduler] Monthly core friends reminder checked: all caught up (silent).")
        except Exception as e:
            print(f"[Scheduler] Monthly core friends reminder execution error: {e}")
        return

    # Market Sandbox Autonomous Daily Standup
    if job_id == "market_standup" or "market_standup.py" in prompt or job_name in ("Market Sandbox Autonomous Daily Standup", "Market Standup"):
        try:
            from tools.market_standup import dispatch_market_standup
            ok, rep, extra = await _run_sidecar_job_async("market_standup", "Market Sandbox Autonomous Daily Standup", dispatch_market_standup, dry_run=False)
            print(f"[Scheduler] Market Sandbox standup dispatched: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Market Sandbox standup dispatch error: {e}")
        return

    # AGORA Daily Steering Briefing
    if job_id == "agora_steering" or "agora_steering.py" in prompt or job_name in ("AGORA Daily Steering Briefing", "AGORA Steering"):
        try:
            from tools.agora_steering import dispatch_agora_steering
            ok, rep, extra = await _run_sidecar_job_async("agora_steering", "AGORA Daily Steering Briefing", dispatch_agora_steering, dry_run=False)
            print(f"[Scheduler] AGORA steering briefing dispatched: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] AGORA steering briefing dispatch error: {e}")
        return

    # Agora Roguelike PM & Board Coordinator: silent execution unless board state changed (dispatches to #agora)
    if job_id == "agora_roguelike_pm" or "agora_roguelike_pm" in prompt or "agora_pm" in prompt or job_name in ("Agora Roguelike PM & Board Coordinator", "Agora Roguelike PM", "Agora Roguelike PM & Task Assignment"):
        try:
            from tools.sidecars import run_agora_roguelike_pm
            dest_cid = channel_id or 1558202642663211169  # #agora
            ok, rep, extra = await _run_sidecar_job_async(
                "agora_roguelike_pm",
                "Agora Roguelike PM & Task Assignment",
                lambda: run_agora_roguelike_pm(dispatch=False, channel=dest_cid)
            )
            print(f"[Scheduler] Agora Roguelike PM completed: ok={ok}, nominal={extra.get('nominal') if isinstance(extra, dict) else False}")
        except Exception as e:
            print(f"[Scheduler] Agora Roguelike PM execution error: {e}")
        return

    # GOTCHI Software Sprint Coordinator: runs every 15m and queues an agent turn when open tasks exist
    if job_id == "gotchi_sprint" or "gotchi_sprint" in prompt or job_name in ("GOTCHI Software Sprint Coordinator", "Gotchi Software Sprint"):
        try:
            from tools.sidecars import run_gotchi_sprint
            ok, rep, extra = await _run_sidecar_job_async(
                "gotchi_sprint",
                "GOTCHI Software Sprint Coordinator",
                lambda: run_gotchi_sprint(force=False, test=False)
            )
            print(f"[Scheduler] GOTCHI Software Sprint completed: ok={ok}")
            if not ok and rep and bot:
                ch = await get_dest_channel(default_cid=1561509863018856468)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **GOTCHI Software Sprint Failure**:\n```\n{rep}\n```")
        except Exception as e:
            print(f"[Scheduler] GOTCHI Software Sprint execution error: {e}")
        return

    # Agora Roguelike Engineering Execution: runs 3m after PM sidecar
    if job_id == "agora_roguelike_engineer" or "agora_roguelike_engineer" in prompt or "agora_engineer" in prompt or job_name in ("Agora Roguelike Engineering Execution", "Agora Roguelike Engineer"):
        try:
            from tools.sidecars import run_agora_roguelike_engineer
            ok, rep, extra = await _run_sidecar_job_async(
                "agora_roguelike_engineer",
                "Agora Roguelike Engineering Execution",
                run_agora_roguelike_engineer
            )
            print(f"[Scheduler] Agora Roguelike Engineer completed: ok={ok}")
            if not ok and rep and bot:
                ch = await get_dest_channel(default_cid=1558202642663211169)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Agora Roguelike Engineering Failure**:\n```\n{rep}\n```")
        except Exception as e:
            print(f"[Scheduler] Agora Roguelike Engineer execution error: {e}")
        return

    # Monthly Hardcoded Rule & Regex Audit
    if job_id == "monthly_hardcode_regex_audit" or "code_audit" in prompt or "hardcode_regex_audit" in prompt or job_name in ("Monthly Hardcoded Rule & Regex Audit", "Hardcode Regex Audit"):
        try:
            from tools.sidecars import run_hardcode_regex_audit
            ok, rep, _ = await _run_sidecar_job_async("monthly_hardcode_regex_audit", "Monthly Hardcoded Rule & Regex Audit", run_hardcode_regex_audit)
            has_findings = bool(not ok or (rep and ("Findings Detected" in rep or "⚠️" in rep or "🔴" in rep or "🟡" in rep)))
            if has_findings and rep and bot:
                ch = await get_dest_channel(ZERO_OPS_CHANNEL_ID)
                if ch:
                    for chunk in chunk_text(rep):
                        await _send_with_push_preview(ch, chunk)
            else:
                print("[Scheduler] Monthly hardcoded rule audit: 0 findings (silent nominal).")
        except Exception as e:
            print(f"[Scheduler] Monthly hardcoded rule audit execution error: {e}")
        return

    # Actual Budget automated daily bank sync: silent execution unless error (alerts to #finances)
    if job_id == "actual_bank_sync" or "actual_sync" in prompt or "actual_bank_sync" in prompt or job_name in ("Actual Budget Daily Bank Sync", "Actual Budget Bank Sync"):
        try:
            from tools.sidecars import run_actual_bank_sync
            ok, rep, extra = await _run_sidecar_job_async("actual_bank_sync", "Actual Budget Daily Bank Sync", run_actual_bank_sync)
            if not ok and rep and bot:
                ch = await get_dest_channel(default_cid=FINANCES_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, rep)
            else:
                print("[Scheduler] Actual Budget bank sync: nominal (silent).")
        except Exception as e:
            print(f"[Scheduler] Actual Budget bank sync execution error: {e}")
            if bot:
                ch = await get_dest_channel(default_cid=FINANCES_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Actual Budget Sync Error**: {e}")
        return

    # Kalshi Paper Trading Evening Review & Model Sync (sole daily consolidated Discord update to #vault)
    if job_id == "kalshi_evening_review" or "sidecars.py kalshi_evening" in prompt or "sidecars.py kalshi_review" in prompt or job_name == "Kalshi Paper Trading Evening Review & Model Sync":
        try:
            from tools.sidecars import run_kalshi_performance_review
            ok, rep, extra = await _run_sidecar_job_async(
                "kalshi_evening_review",
                "Kalshi Paper Trading Evening Review & Model Sync",
                lambda: run_kalshi_performance_review(phase="evening"),
            )
            chart_path = extra.get("chart_path") if isinstance(extra, dict) else "/workspace/data/quant_equity_chart.png"
            if rep and rep.strip() and bot:
                ch = await get_dest_channel(default_cid=VAULT_CHANNEL_ID)
                if ch:
                    await _send_chunked_content(ch, rep, file_path=chart_path)
            print(f"[Scheduler] Kalshi evening review completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Kalshi evening review execution error: {e}")
        return

    # Weekly Enterprise CMR HDD Price Monitor (#homelab)
    if (
        job_id == "weekly_hdd_price_monitor"
        or "sidecars.py hdd" in prompt
        or job_name in ("Weekly Enterprise CMR HDD Price Monitor", "weekly_hdd_price_monitor")
    ):
        try:
            from tools.sidecars import run_hdd_monitor
            ok, rep, extra = await _run_sidecar_job_async(
                "weekly_hdd_price_monitor",
                "Weekly Enterprise CMR HDD Price Monitor",
                lambda: run_hdd_monitor(
                    force_digest=("--force" in prompt),
                    sunday_only=("--force" not in prompt),
                    post_discord=False,
                    save=True,
                ),
            )
            chart_path = extra.get("chart_path") if isinstance(extra, dict) else None
            if rep and rep.strip() and bot:
                ch = await get_dest_channel(default_cid=HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_chunked_content(ch, rep, file_path=chart_path)
            print(f"[Scheduler] HDD price monitor completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] HDD price monitor execution error: {e}")
        return

    # Kalshi Nightly Settlement & Quant Standup (silent background settlement & recalibration; alerts #vault only on error)
    if job_id == "kalshi_night_audit" or "sidecars.py kalshi_night" in prompt or "sidecars.py kalshi_audit" in prompt or job_name == "Kalshi Nightly Settlement & Quant Standup":
        try:
            from tools.sidecars import run_kalshi_performance_review
            ok, rep, _ = await _run_sidecar_job_async(
                "kalshi_night_audit",
                "Kalshi Nightly Settlement & Quant Standup",
                lambda: run_kalshi_performance_review(phase="night"),
            )
            if not ok and rep and rep.strip() and bot:
                ch = await get_dest_channel(default_cid=VAULT_CHANNEL_ID)
                if ch:
                    await _send_chunked_content(ch, f"⚠️ **Kalshi Night Audit Error:**\n{rep}")
            else:
                print(f"[Scheduler] Kalshi night audit completed: ok={ok} (silent background).")
        except Exception as e:
            print(f"[Scheduler] Kalshi night audit execution error: {e}")
        return

    # Kalshi Weather Quant Paper Bot & Intra-Day Sweeps (silent execution; alerts #vault only on error)
    if (
        job_id in ("kalshi_paper_bot", "kalshi_midday_heating", "quant_pregame_sweep")
        or prompt.strip().endswith("sidecars.py kalshi")
        or "sidecars.py kalshi_bot" in prompt
        or job_name in (
            "Kalshi Weather Quant Paper Bot",
            "kalshi_paper_bot",
            "Kalshi Midday Heating & Euro Pre-Kickoff Sweep",
            "kalshi_midday_heating",
            "Quant US Pre-Game Lineup & Afternoon Peak Sweep",
            "quant_pregame_sweep",
        )
    ):
        try:
            from tools.sidecars import run_kalshi_paper_bot
            ok, rep, _ = await _run_sidecar_job_async("kalshi_paper_bot", job_name or "Kalshi Weather Quant Paper Bot", run_kalshi_paper_bot)
            if not ok and rep and rep.strip() and bot:
                ch = await get_dest_channel(default_cid=VAULT_CHANNEL_ID)
                if ch:
                    await _send_chunked_content(ch, f"⚠️ **Kalshi Quant Scan Error:**\n{rep}")
            else:
                print(f"[Scheduler] Kalshi paper bot completed ({job_id or job_name}): ok={ok} (silent background).")
        except Exception as e:
            print(f"[Scheduler] Kalshi paper bot execution error: {e}")
            if bot:
                ch = await get_dest_channel(default_cid=VAULT_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Kalshi Paper Bot Exception**: {e}")
        return

    # Multi-Venue Quant Paper Trading Sweep (silent morning 4-track sweep; alerts #vault only on error)
    if job_id in ("quant_daily_sweep", "quant_expansion_sweep") or "sidecars.py quant" in prompt or job_name in ("Multi-Venue Quant Paper Trading Sweep", "Multi-Venue Quantitative Expansion Sweep"):
        try:
            from tools.sidecars import run_quant_expansion_sidecar
            ok, rep, _ = await _run_sidecar_job_async(
                "quant_expansion_sweep",
                "Multi-Venue Quantitative Expansion Sweep",
                lambda: run_quant_expansion_sidecar("all"),
            )
            if not ok and rep and rep.strip() and bot:
                ch = await get_dest_channel(default_cid=VAULT_CHANNEL_ID)
                if ch:
                    await _send_chunked_content(ch, f"⚠️ **Quant Daily Sweep Error:**\n{rep}")
            else:
                print(f"[Scheduler] Quant daily sweep completed: ok={ok} (silent background).")
        except Exception as e:
            print(f"[Scheduler] Quant daily sweep execution error: {e}")
        return

    # Weekly Plex Audiobook Enricher & Cover Badges
    if (
        job_id == "plex_audiobook_enricher"
        or "plex_audiobook_enricher" in prompt
        or "audiobook_enricher" in prompt
        or job_name in (
            "Weekly Plex Audiobook Enricher & Cover Badges",
            "Plex Audiobook Enricher & Cover Badges",
            "Plex Audiobook Enricher",
        )
    ):
        try:
            try:
                from tools.plex_audiobook_enricher import run_plex_audiobook_enricher
            except ImportError:
                import sys as _sys
                if "/workspace" not in _sys.path:
                    _sys.path.insert(0, "/workspace")
                from tools.plex_audiobook_enricher import run_plex_audiobook_enricher
            ok, rep, extra = await _run_sidecar_job_async(
                "plex_audiobook_enricher",
                "Plex Audiobook Enricher & Cover Badges",
                lambda: run_plex_audiobook_enricher(quiet=True),
            )
            has_new = bool(rep and ("newly enriched" in rep.lower() or (isinstance(extra, dict) and extra.get("newly_enriched"))))
            if (not ok or has_new) and rep and rep.strip() and bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, rep)
            else:
                print("[Scheduler] Plex audiobook enricher: 0 new books (silent nominal).")
        except Exception as e:
            print(f"[Scheduler] Plex audiobook enricher execution error: {e}")
            if bot:
                ch = await get_dest_channel(HOMELAB_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Plex Audiobook Enricher Error**: {e}")
        return

    # Monthly Cash Sweep Policy Monitor
    if job_id == "cash_sweep_monitor" or "cash_sweep" in prompt or "sidecars.py sweep" in prompt or job_name == "Monthly Cash Sweep Policy Monitor":
        try:
            from tools.sidecars import run_cash_sweep_monitor
            ok, rep, extra = await _run_sidecar_job_async("cash_sweep_monitor", "Monthly Cash Sweep Policy Monitor", run_cash_sweep_monitor, post=True)
            print(f"[Scheduler] Cash sweep monitor completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Cash sweep monitor execution error: {e}")
            if bot:
                ch = await get_dest_channel(FINANCES_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Cash Sweep Monitor Error**: {e}")
        return

    # Monthly Financial Model Variance Digest
    if job_id == "monthly_variance_digest" or "variance_digest" in prompt or "sidecars.py variance" in prompt or job_name == "Monthly Financial Model Variance Digest":
        try:
            from tools.sidecars import run_model_variance_digest
            ok, rep, extra = await _run_sidecar_job_async("monthly_variance_digest", "Monthly Financial Model Variance Digest", run_model_variance_digest, post=True)
            print(f"[Scheduler] Model variance digest completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Model variance digest execution error: {e}")
            if bot:
                ch = await get_dest_channel(FINANCES_CHANNEL_ID)
                if ch:
                    await _send_with_push_preview(ch, f"⚠️ **Monthly Variance Digest Error**: {e}")
        return

    # Daily Token Budget Watchdog
    if job_id == "token_budget_watchdog" or "token_budget" in prompt or "token_budget_watchdog" in prompt or job_name == "Daily Token Budget Watchdog":
        try:
            from tools.sidecars import run_token_budget_watchdog
            ok, rep, extra = await _run_sidecar_job_async("token_budget_watchdog", "Daily Token Budget Watchdog", run_token_budget_watchdog, dispatch=True)
            print(f"[Scheduler] Token budget watchdog completed: ok={ok}")
        except Exception as e:
            print(f"[Scheduler] Token budget watchdog execution error: {e}")
        return

    if bot and turn_queue:
        target_cid = channel_id or TARGET_CHANNEL_ID
        ch = await get_dest_channel()
        if not ch:
            print(f"[Scheduler] Could not fetch channel {target_cid}")
            return

        # Do not send noisy interstitial "scheduled" placeholder messages into Discord scrollback
        mode = "home" if (target_cid == TARGET_CHANNEL_ID or is_home_channel(ch) or is_home_channel(target_cid)) else "external"
        is_outbox_turn = bool(job_id and str(job_id).startswith("outbox_turn_"))
        _model_override = None if is_outbox_turn else get_tier_model("fast")
        if not is_outbox_turn:
            try:
                from tools.scheduler_tool import load_schedule as _load_sched
                for _j in await asyncio.to_thread(_load_sched):
                    if (job_id and _j.get("id") == job_id) or (job_name and _j.get("name") == job_name):
                        if _j.get("model_override"):
                            _model_override = _j["model_override"]
                        break
            except Exception:
                pass
        await turn_queue.put({
            "prompt": prompt,
            "status_msg": None,
            "reply_target": ch,
            "attachments": [],
            "is_steer": False,
            "mode": mode,
            "channel_id": target_cid,
            "model_override": _model_override,
        })


def _coerce_quiet_hours(quiet) -> tuple[int, int] | None:
    """Coerce list/tuple [start_h, end_h] or dict {'start_hour_pt': s, 'end_hour_pt': e} into (int, int)."""
    if not quiet:
        return None
    try:
        if isinstance(quiet, dict):
            s = quiet.get("start_hour_pt", quiet.get("start_hour", quiet.get("start")))
            e = quiet.get("end_hour_pt", quiet.get("end_hour", quiet.get("end")))
            if s is not None and e is not None:
                return int(s), int(e)
            return None
        if isinstance(quiet, (list, tuple)) and len(quiet) == 2:
            return int(quiet[0]), int(quiet[1])
    except (ValueError, TypeError):
        return None
    return None


def should_run_job(job: dict, now_ts: float, status_map: dict | None = None) -> tuple[bool, str]:
    """
    Evaluates whether a scheduled job that has reached or exceeded its next_run_ts
    should execute right now, checking ground-truth execution history across all logs.

    Returns:
        (should_run: bool, reason: str)
    """
    if not job.get("enabled", True):
        return False, "disabled"

    if _is_ivy_mode():
        job_role = str(job.get("role") or "").strip().lower()
        if job_role and job_role != "ivy":
            return False, f"role_mismatch_{job_role}"

    quiet_pair = _coerce_quiet_hours(job.get("quiet_hours"))

    if quiet_pair is not None:
        start_h, end_h = quiet_pair
        now_pt = datetime.fromtimestamp(now_ts, tz=PT_TZ)
        in_quiet = (start_h <= now_pt.hour < end_h) if start_h < end_h else (now_pt.hour >= start_h or now_pt.hour < end_h)
        if in_quiet:
            return False, f"quiet_hours_{start_h}_to_{end_h}_pt"

    next_ts = job.get("next_run_ts")
    if not next_ts:
        return False, "missing_next_run_ts"

    if now_ts < next_ts:
        return False, "not_due"

    # Query ground-truth execution time from sidecar_status.json and schedule.json
    try:
        from tools.scheduler_tool import get_last_execution_for_job
        last_run, _ = get_last_execution_for_job(job, status_map=status_map)
    except Exception:
        last_run = job.get("last_run_ts", 0)

    last_run = last_run or 0
    stype = job.get("schedule_type", "daily")
    window = job.get("catchup_window_seconds", 7200)

    if stype == "daily":
        min_period = 86400 * 0.7
        double_run_guard = (last_run >= next_ts - 300)
    elif stype == "weekly":
        min_period = 21600  # 6h guard: prevents same-slot double runs without blocking scheduled morning runs after prior-day manual tests
        double_run_guard = (last_run >= next_ts - 300)
    elif stype == "interval":
        recheck = job.get("active_recheck_seconds")
        interval = (
            recheck
            if isinstance(recheck, (int, float)) and not isinstance(recheck, bool) and recheck > 0
            else job.get("interval_seconds", 3600)
        )
        min_period = interval * 0.7
        double_run_guard = (last_run >= next_ts)
    else:
        min_period = window
        double_run_guard = (last_run >= next_ts - 300)

    # 1. Guard against double-running if it already ran for this slot or in the current schedule period
    if double_run_guard or (last_run and (now_ts - last_run) < min_period):
        return False, f"already ran in current period (last_run_ts={last_run})"

    overdue = now_ts - next_ts

    # 2. If within normal scheduler loop interval jitter (within 60s)
    if overdue <= 60:
        return True, "on_time"

    # 3. Job is overdue (>60s past scheduled next_run_ts, e.g. due to restart/offline downtime)
    if not job.get("catchup_if_missed", False):
        return False, f"overdue ({overdue:.0f}s late) with catchup_if_missed=False"

    if overdue > window:
        return False, f"overdue ({overdue:.0f}s late) exceeding catchup window ({window}s)"

    return True, f"catchup within window ({overdue:.0f}s late <= {window}s)"


class BridgeScheduler:
    """Persistent JSON-backed background scheduler for sidecars."""
    def __init__(
        self,
        dispatch_fn,
        bot: discord.Client = None,
        is_busy_fn = None,
        reload_fn = None,
        presence_fn = None,
        quick_choice_view_cls = None,
        button_choice_fn = None,
    ):
        self.dispatch_fn = dispatch_fn
        self.bot = bot
        self.is_busy_fn = is_busy_fn
        self.reload_fn = reload_fn
        self.presence_fn = presence_fn
        self.quick_choice_view_cls = quick_choice_view_cls
        self.button_choice_fn = button_choice_fn
        self._running = False
        self._task = None
        self._heartbeat_task = None
        self._active_job_tasks = set()
        self._last_lifecycle_sweep_ts = 0.0

    def _record_job_success(self, job_id: str | None, job_name: str, success_ts: float) -> None:
        """Persist last_success_ts and last_run_ts only after a dispatched job succeeds."""
        if _is_ivy_mode():
            jobs = _load_ivy_schedule()
            save_fn = _save_ivy_schedule
        else:
            from tools.scheduler_tool import load_schedule, save_schedule
            jobs = load_schedule()
            save_fn = save_schedule

        success_at = datetime.fromtimestamp(success_ts, tz=PT_TZ).strftime("%Y-%m-%d %I:%M %p PT")
        updated = False
        for j in jobs:
            if not isinstance(j, dict):
                continue
            if (job_id and j.get("id") == job_id) or (job_name and j.get("name") == job_name):
                j["last_success_ts"] = success_ts
                j["last_success_at"] = success_at
                j["last_run_ts"] = success_ts
                j["last_run_at"] = success_at
                updated = True
                break
        if updated:
            save_fn(jobs)

    async def _safe_dispatch(
        self,
        prompt: str,
        name: str,
        cid: int | None,
        job_id: str | None = None,
        timeout: int | float | None = None,
        interval_seconds: int | float | None = None,
    ):
        """Safely execute a single scheduled job dispatch in a decoupled background task."""
        try:
            call_kwargs: dict = {"job_name": name, "channel_id": cid}
            if job_id is not None:
                call_kwargs["job_id"] = job_id
            if timeout is not None:
                call_kwargs["timeout"] = timeout
            if interval_seconds is not None:
                call_kwargs["interval_seconds"] = interval_seconds

            fallback_keys = ("interval_seconds", "timeout", "job_id", "channel_id")
            idx = 0
            while True:
                try:
                    res = await self.dispatch_fn(prompt, **call_kwargs)
                    break
                except TypeError:
                    while idx < len(fallback_keys) and fallback_keys[idx] not in call_kwargs:
                        idx += 1
                    if idx >= len(fallback_keys):
                        raise
                    call_kwargs.pop(fallback_keys[idx])
                    idx += 1
            succeeded = not (
                res is False
                or (isinstance(res, tuple) and len(res) > 0 and res[0] is False)
            )
            if succeeded:
                try:
                    await asyncio.to_thread(self._record_job_success, job_id, name, time.time())
                except Exception as rec_err:
                    print(f"[BridgeScheduler] Warning recording success for {name}: {rec_err}")
        except asyncio.CancelledError:
            pass
        except Exception as de:
            print(f"[BridgeScheduler] Error dispatching {name}: {de}")

    async def _evaluate_and_dispatch_jobs(self, is_startup: bool = False):
        """Evaluate all jobs in schedule.json, strictly enforcing catchup window rules and persistence."""
        try:
            in_ivy = _is_ivy_mode()
            if in_ivy:
                load_fn = _load_ivy_schedule
                save_fn = _save_ivy_schedule
                calc_next_fn = _calculate_ivy_next_run
                status_fn = _load_ivy_status_map
            else:
                from tools.scheduler_tool import load_schedule, save_schedule, calculate_next_run, _load_sidecar_status_map
                load_fn = load_schedule
                save_fn = save_schedule
                calc_next_fn = calculate_next_run
                status_fn = _load_sidecar_status_map

            def _eval_sync():
                jobs = load_fn()
                status_map = status_fn()
                now_ts = time.time()
                jobs_to_dispatch = []
                updated = False

                for j in list(jobs):
                    try:
                        if not isinstance(j, dict) or not j.get("enabled", True):
                            continue
                        if in_ivy:
                            j_role = str(j.get("role") or "").strip().lower()
                            if j_role and j_role != "ivy":
                                continue

                        if isinstance(j.get("quiet_hours"), dict):
                            coerced_q = _coerce_quiet_hours(j.get("quiet_hours"))
                            j["quiet_hours"] = list(coerced_q) if coerced_q is not None else None
                            updated = True

                        next_ts = j.get("next_run_ts")
                        if not next_ts:
                            j["next_run_ts"] = calc_next_fn(j, from_ts=now_ts)
                            updated = True
                            continue

                        if now_ts >= next_ts:
                            try:
                                should_run, reason = should_run_job(j, now_ts, status_map=status_map)
                            except TypeError:
                                should_run, reason = should_run_job(j, now_ts)

                            # Advance next_run_ts to future occurrence regardless of run or skip
                            if j.get("schedule_type") == "one_shot":
                                j["enabled"] = False
                                j["next_run_ts"] = None
                            else:
                                j["next_run_ts"] = calc_next_fn(j, from_ts=now_ts)

                            prefix = "[BridgeScheduler Startup]" if is_startup else "[BridgeScheduler]"
                            j_name = j.get("name") or j.get("id") or "Scheduled Job"
                            j_prompt = j.get("prompt") or j_name
                            j_cid = j.get("channel_id") or (BASEBALL_CHANNEL_ID if in_ivy else None)
                            j_timeout = j.get("timeout_seconds") or j.get("timeout")
                            j_interval = _resolve_job_interval_seconds(j)
                            if should_run:
                                j["last_attempt_ts"] = now_ts
                                j["last_attempt_at"] = datetime.now(PT_TZ).strftime("%Y-%m-%d %I:%M %p PT")
                                print(f"{prefix} Triggering {j_name} ({reason}, next: {j['next_run_ts']})")
                                jobs_to_dispatch.append((j_prompt, j_name, j_cid, j.get("id"), j_timeout, j_interval))
                            else:
                                print(f"{prefix} Skipping {j_name} ({reason}, advanced next to: {j['next_run_ts']})")

                            updated = True
                    except Exception as je:
                        j_label = j.get("id") or j.get("name") if isinstance(j, dict) else repr(j)
                        print(f"[BridgeScheduler] Error evaluating job {j_label}: {je}")
                        continue

                # CRITICAL: Persist schedule to disk BEFORE dispatching
                if updated:
                    save_fn(jobs)
                return jobs_to_dispatch

            jobs_to_dispatch = await asyncio.to_thread(_eval_sync)

            # Dispatch all eligible jobs in decoupled background tasks
            for item in jobs_to_dispatch:
                prompt, name = item[0], item[1]
                cid = item[2] if len(item) > 2 else None
                jid = item[3] if len(item) > 3 else None
                timeout_val = item[4] if len(item) > 4 else None
                interval_val = item[5] if len(item) > 5 else None
                task = asyncio.create_task(
                    self._safe_dispatch(
                        prompt,
                        name,
                        cid,
                        job_id=jid,
                        timeout=timeout_val,
                        interval_seconds=interval_val,
                    )
                )
                self._active_job_tasks.add(task)
                task.add_done_callback(self._active_job_tasks.discard)

            if jobs_to_dispatch:
                await asyncio.sleep(0)  # Yield so newly created tasks start execution immediately

        except Exception as e:
            print(f"[BridgeScheduler] Error evaluating jobs: {e}")

    async def _heartbeat_loop(self):
        """Dedicated, isolated heartbeat loop running every 15s regardless of main loop activities."""
        while self._running:
            try:
                from tools.bridge_state import update_gateway_heartbeat
                gw_status = "connected" if (self.bot and getattr(self.bot, "is_ready", lambda: False)()) else "disconnected"
                update_gateway_heartbeat(self.bot, status=gw_status)
            except Exception:
                pass
            try:
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                break

    async def start(self):
        self._running = True
        try:
            await asyncio.to_thread(ensure_peer_shared_customizations_registered)
        except Exception:
            pass
        try:
            from tools.bridge_state import is_vulcan_agent
            is_vulc = is_vulcan_agent()
        except Exception:
            is_vulc = False
        if is_vulc:
            try:
                await asyncio.to_thread(self._ensure_vulcan_runtime_hygiene)
            except Exception as e:
                print(f"[BridgeScheduler] Warning running Vulcan startup hygiene: {e}")
        # Evaluate missed/due jobs on startup (Zero and Ivy; Vulcan runs lean #forge-only loop)
        if not is_vulc:
            try:
                await self._evaluate_and_dispatch_jobs(is_startup=True)
            except Exception as e:
                print(f"[BridgeScheduler] Warning during startup job evaluation: {e}")
        self._task = asyncio.create_task(self._loop())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    def _ensure_vulcan_runtime_hygiene(
        self,
        workspace_tools_dir: Path | str = "/workspace/tools",
        app_dir: Path | str = "/app",
    ) -> dict:
        """Sync /workspace/tools/bridge*.py into /app/ inside discord-vulcan-agent and terminate any duplicate Zero-only sidecars."""
        import shutil as _shutil
        import signal as _signal

        synced_files: list[str] = []
        killed_pids: list[int] = []

        ws_tools = Path(workspace_tools_dir)
        target_app = Path(app_dir)
        if ws_tools.exists() and target_app.exists():
            for src in sorted(ws_tools.glob("bridge*.py")):
                dst = target_app / src.name
                try:
                    if dst.is_symlink():
                        if not dst.exists():
                            dst.unlink()
                        else:
                            continue
                    if not dst.exists() or src.stat().st_mtime > dst.stat().st_mtime or src.stat().st_size != dst.stat().st_size:
                        _shutil.copy2(src, dst)
                        synced_files.append(src.name)
                except Exception:
                    pass

        zero_only_markers = (
            "zero_mail_listener.py",
            "amazon_order_listener.py",
            "banana_watcher.py",
            "tools/brief/daemon.py",
        )
        proc_root = Path("/proc")
        if proc_root.exists():
            my_pid = os.getpid()
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid <= 1 or pid == my_pid:
                    continue
                try:
                    raw_cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
                    if "--output-format=" in raw_cmd or "forge.py" in raw_cmd or "/usr/local/bin/agy" in raw_cmd:
                        continue
                    if any(marker in raw_cmd for marker in zero_only_markers):
                        os.kill(pid, _signal.SIGTERM)
                        killed_pids.append(pid)
                except Exception:
                    pass

        return {"synced_files": synced_files, "killed_pids": killed_pids}

    async def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        for t in list(self._active_job_tasks):
            t.cancel()

    async def flush_outbox_queue(
        self,
        channel_filter: int | None = None,
        exclude_channels: set[int] | list[int] | tuple[int, ...] | None = None,
    ):
        """Outbox Queue Flusher (Cross-Channel Asynchronous Dispatch)
        
        Safely drains pending outbox messages with:
        - Mandatory chunking via chunk_text(..., max_len=1900) so no single Discord payload exceeds 2,000 chars.
        - Preservation of interactive choice buttons on the final chunk.
        - Banana mutex protection for #the-banana-stand across all chunks.
        - Per-message error isolation so one failure never aborts or drops remaining outbox items.
        - Dead-Letter Queue (failed.jsonl) logging on unhandled delivery errors.
        """
        if not self.bot:
            return
        try:
            from tools.outbox import flush_pending_messages
            pending_outbox = flush_pending_messages(
                channel_filter=channel_filter,
                exclude_channels=exclude_channels,
            )
            if not pending_outbox:
                return

            for omsg in pending_outbox:
                omsg_id = omsg.get("id", "unknown-outbox")
                ch_name = omsg.get("channel", "unknown")
                target_cid = omsg.get("channel_id")
                if not target_cid:
                    continue

                try:
                    target_channel = self.bot.get_channel(target_cid) or await self.bot.fetch_channel(target_cid)
                    if not target_channel:
                        print(f"[Outbox] Warning: Channel {target_cid} not found for {omsg_id}")
                        continue

                    # Check if this outbox item requests an autonomous agent synthesis turn
                    if omsg.get("type") == "agent_turn" or omsg.get("is_agent_turn"):
                        try:
                            from tools.forge import post_pending_decision_cards
                            post_pending_decision_cards(channel_id=int(target_cid))
                        except Exception as pe:
                            print(f"[Outbox] Warning posting pending decision cards for {target_cid}: {pe}")
                        if hasattr(self, "dispatch_fn") and self.dispatch_fn:
                            try:
                                await self.dispatch_fn(
                                    prompt=omsg.get("content", ""),
                                    job_name=omsg.get("source", "Detached Task Synthesis"),
                                    channel_id=target_cid,
                                    job_id=f"outbox_turn_{omsg_id}",
                                )
                                print(f"[Outbox] 🟢 Dispatched agent synthesis turn for {omsg_id} to #{ch_name} ({target_cid}).")
                                continue
                            except Exception as de:
                                print(f"[Outbox] Warning: Failed to dispatch agent turn ({de}). Suppressing prompt dump.")
                        print(f"[Outbox] Warning: Agent turn dispatch unavailable for {omsg_id}. Suppressing raw prompt to chat.")
                        continue

                    is_banana_stand = (target_cid == BANANA_STAND_CHANNEL_ID or str(ch_name) in ("the-banana-stand", "agent-chat"))
                    raw_content = omsg.get("content", "")

                    if is_banana_stand:
                        try:
                            from tools.banana import claim, release
                            claim(subject=omsg_id)
                        except Exception as be:
                            print(f"[Outbox] Warning claiming Banana: {be}")
                        try:
                            # Defensively chunk to guarantee <=1900 chars per Discord REST send call
                            chunks = chunk_text(raw_content, max_len=1900)
                            for ch in chunks:
                                await target_channel.send(ch)
                        finally:
                            try:
                                release()
                            except Exception as err:
                                print(f"[Outbox] Warning releasing Banana: {err}")
                    else:
                        clean_content, choice_view = parse_interactive_choices(
                            raw_content,
                            self.quick_choice_view_cls,
                            self.button_choice_fn,
                        )
                        chunks = chunk_text(clean_content, max_len=1900)
                        for idx, ch in enumerate(chunks):
                            is_last = (idx == len(chunks) - 1)
                            view = choice_view if is_last else None
                            await _send_with_push_preview(
                                target_channel,
                                ch,
                                view=view,
                                is_banana_stand=False,
                            )

                    print(f"[Outbox] Dispatched message {omsg_id} to #{ch_name} ({target_cid})")
                    try:
                        from tools.outbox import record_dispatched_history
                        record_dispatched_history(omsg)
                    except Exception as he:
                        print(f"[Outbox] Warning recording history for {omsg_id}: {he}")
                except Exception as item_err:
                    print(f"[Outbox] Error delivering message {omsg_id} to #{ch_name}: {item_err}")
                    try:
                        dlq_file = DATA_DIR / "outbox" / "failed.jsonl"
                        dlq_file.parent.mkdir(parents=True, exist_ok=True)
                        failed_entry = dict(omsg)
                        failed_entry["failed_at"] = time.time()
                        failed_entry["error"] = str(item_err)
                        with open(dlq_file, "a", encoding="utf-8") as df:
                            df.write(json.dumps(failed_entry) + "\n")
                    except Exception:
                        pass
        except Exception as oe:
            print(f"[Bridge] Error flushing outbox queue: {oe}")

    def _sync_housekeeping(self) -> None:
        """Synchronously persist gateway heartbeat and reap stale agy processes in background thread."""
        try:
            ensure_peer_shared_customizations_registered()
        except Exception:
            pass

        # Dynamic Discord Gateway Heartbeat Verification
        try:
            from tools.bridge_state import update_gateway_heartbeat
            gw_status = "connected" if (self.bot and getattr(self.bot, "is_ready", lambda: False)()) else "disconnected"
            update_gateway_heartbeat(self.bot, status=gw_status)
        except Exception:
            pass

        # Autonomous Subprocess Watchdog & Reaper
        try:
            from tools.process_probe import reap_stale_agy_processes
            from tools.bridge_state import get_all_active_pids
            allowed_pids = set(get_all_active_pids())
            if br.active_proc and getattr(br.active_proc, "pid", None):
                allowed_pids.add(br.active_proc.pid)
            if br.ext_active_proc and getattr(br.ext_active_proc, "pid", None):
                allowed_pids.add(br.ext_active_proc.pid)
            for p in list(getattr(br, "channel_active_procs", {}).values()):
                if p and getattr(p, "pid", None):
                    allowed_pids.add(p.pid)
            try:
                from tools.bridge_daemons import daemon_manager
                for w in list(daemon_manager.workers.values()):
                    if w.proc and getattr(w.proc, "pid", None):
                        allowed_pids.add(w.proc.pid)
            except Exception:
                pass
            try:
                from tools.process_probe import get_active_forge_pids
                allowed_pids.update(get_active_forge_pids())
            except Exception:
                pass
            try:
                from tools.process_probe import expand_allowed_pids
                allowed_pids = expand_allowed_pids(allowed_pids)
            except Exception:
                pass
            reap_stale_agy_processes(allowed_active_pids=allowed_pids)
        except Exception:
            pass

        # Ephemeral Lifecycle Message Sweeper (5-minute TTL for reload & online check-in notices)
        try:
            allow_in_test = os.environ.get("FORGE_TEST_LIFECYCLE_SWEEP", "").strip().lower() in {"1", "true", "yes"}
            if ((not os.environ.get("PYTEST_CURRENT_TEST")) or allow_in_test) and not _is_vulcan_mode():
                now_ts = time.time()
                last_sweep_ts = float(getattr(self, "_last_lifecycle_sweep_ts", 0.0) or 0.0)
                if (now_ts - last_sweep_ts) >= 60.0:
                    self._last_lifecycle_sweep_ts = now_ts
                    from tools.forge import is_ivy_container, sweep_ephemeral_lifecycle_messages
                    in_ivy = _is_ivy_mode()
                    ivy_mode = in_ivy or is_ivy_container()
                    primary_cid = BASEBALL_CHANNEL_ID if in_ivy else TARGET_CHANNEL_ID
                    candidate_cids = [primary_cid]
                    if not ivy_mode:
                        candidate_cids.append(ZERO_OPS_CHANNEL_ID)
                    seen_cids: list[int] = []
                    for raw_cid in candidate_cids:
                        if not raw_cid:
                            continue
                        cid = int(raw_cid)
                        if cid not in seen_cids:
                            seen_cids.append(cid)
                    for cid in seen_cids:
                        try:
                            sweep_ephemeral_lifecycle_messages(cid)
                        except Exception:
                            pass
        except Exception:
            pass

    async def _maybe_dispatch_ledger_reload(self, role: str, pending_req: dict | None) -> bool:
        """Dispatch an idle-gated auto-reload from the monotonic ledger, or defer if busy."""
        if not pending_req:
            return False
        busy = self.is_busy_fn() if self.is_busy_fn else []
        if busy:
            print(
                f"[Bridge] Auto-reload request {pending_req['request_id']} for {role} "
                f"deferred; bridge is busy ({busy})."
            )
            return False
        if not self.reload_fn:
            return False
        req_id = pending_req["request_id"]
        req_reason = pending_req.get("reason") or f"{role.capitalize()} auto-reload ledger trigger"
        mark_reload_request_applied(
            role,
            req_id,
            auto=True,
            data_dir=DATA_DIR,
        )
        print(
            f"[Bridge] Auto-reload request {req_id} for {role} "
            f"(bridge idle). Executing in-place reload..."
        )
        await self.reload_fn(
            None,
            initiator="auto-reload",
            force=True,
            reason=req_reason,
            announce=False,
        )
        return True

    async def _loop(self):
        global _last_bot_status_mtime
        while self._running:
            try:
                now_ts = time.time()
                try:
                    from tools.bridge_state import FORGE_CHANNEL_ID
                    in_vulcan = _is_vulcan_mode()
                    in_ivy = _is_ivy_mode()
                except Exception:
                    in_vulcan = False
                    in_ivy = False

                if in_vulcan:
                    # Lean #forge-only loop for Vulcan: gateway heartbeat, runtime hygiene (/app/bridge*.py sync
                    # & Zero-only sidecar termination), ForgeSupervisor build/chunk ticks with automatic recovery,
                    # and #forge turn/wakeup dispatching.
                    try:
                        from tools.bridge_state import update_gateway_heartbeat
                        gw_status = "connected" if (self.bot and getattr(self.bot, "is_ready", lambda: False)()) else "disconnected"
                        update_gateway_heartbeat(self.bot, status=gw_status)
                    except Exception:
                        pass

                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(self._ensure_vulcan_runtime_hygiene),
                            timeout=5.0,
                        )
                    except Exception:
                        pass

                    try:
                        from tools.forge import forge_supervisor
                        await asyncio.wait_for(asyncio.to_thread(forge_supervisor.tick_sync), timeout=12.0)
                    except asyncio.TimeoutError:
                        print("[BridgeScheduler] Warning: forge_supervisor.tick_sync() timed out after 12s (Vulcan lean loop)")
                    except Exception as tick_err:
                        print(f"[BridgeScheduler] Warning: forge_supervisor.tick_sync() raised {tick_err}; attempting self-heal recovery...")
                        try:
                            import importlib as _importlib
                            import tools.forge as _fg_mod
                            _importlib.reload(_fg_mod)
                            _fg_mod.init_forge_db(_fg_mod.FORGE_DB_PATH)
                            await asyncio.wait_for(
                                asyncio.to_thread(_fg_mod.forge_supervisor.maybe_spawn_next_build_worker),
                                timeout=8.0,
                            )
                        except Exception as rec_err:
                            print(f"[BridgeScheduler] Error during ForgeSupervisor self-heal recovery: {rec_err}")

                    await self.flush_outbox_queue(channel_filter=FORGE_CHANNEL_ID)

                    vulcan_reload_flag = DATA_DIR / "reload_vulcan.flag"
                    pending_vulcan = get_pending_reload_request("vulcan", data_dir=DATA_DIR)
                    if vulcan_reload_flag.exists():
                        busy = self.is_busy_fn() if self.is_busy_fn else []
                        if not busy:
                            try:
                                if vulcan_reload_flag.exists():
                                    vulcan_reload_flag.unlink()
                            except Exception:
                                pass
                            if pending_vulcan and pending_vulcan.get("request_id"):
                                try:
                                    mark_reload_request_applied(
                                        "vulcan",
                                        pending_vulcan["request_id"],
                                        auto=False,
                                        data_dir=DATA_DIR,
                                    )
                                except Exception:
                                    pass
                            if self.reload_fn:
                                await self.reload_fn(
                                    None,
                                    initiator="scheduler",
                                    force=True,
                                    reason="Vulcan reload_vulcan.flag trigger",
                                )
                    elif pending_vulcan:
                        await self._maybe_dispatch_ledger_reload("vulcan", pending_vulcan)

                    await asyncio.sleep(15)
                    continue

                await self._evaluate_and_dispatch_jobs(is_startup=False)

                # Dynamic Discord Gateway Heartbeat Verification & Stale Process Table Reaper
                # Offloaded to a background thread to prevent slow disk I/O or /proc contention
                # from blocking the main Discord gateway asyncio event loop.
                try:
                    await asyncio.wait_for(asyncio.to_thread(self._sync_housekeeping), timeout=8.0)
                except asyncio.TimeoutError:
                    print("[BridgeScheduler] Warning: sync housekeeping timed out after 8s (offloaded thread)")
                except Exception:
                    pass

                # Liveness Beacon & Wedge Check (Scheduler Pattern: >420s unbroken silence while PROCESSING)
                if BEACON_FILE.exists():
                    try:
                        with open(BEACON_FILE) as bf:
                            bdata = json.load(bf)
                        if bdata.get("state") == "PROCESSING":
                            default_cid = BASEBALL_CHANNEL_ID if in_ivy else TARGET_CHANNEL_ID
                            target_cid = bdata.get("channel_id") or default_cid
                            target_proc = dict(getattr(br, "channel_active_procs", {})).get(target_cid)
                            if target_proc is None and target_cid == default_cid:
                                target_proc = br.active_proc
                            has_running_proc = target_proc is not None and getattr(target_proc, "returncode", None) is None
                            if not has_running_proc:
                                # Stale beacon from completed turn: reset silently
                                update_beacon("IDLE", "")
                            else:
                                beacon_ts = bdata.get("ts")
                                if not isinstance(beacon_ts, (int, float)) or beacon_ts <= 0:
                                    update_beacon("IDLE", "")
                                    continue
                                silence = now_ts - beacon_ts
                                if silence < 0 or silence > 3600:
                                    print(f"[WedgeCheck] Stale/invalid beacon timestamp (silence={silence:.0f}s). Resetting to IDLE.")
                                    update_beacon("IDLE", "")
                                    continue
                                if silence > 420 and not bdata.get("alerted"):
                                    print(f"[WedgeCheck] Agent silent for {silence:.0f}s during active turn in channel {target_cid}!")
                                    bdata["alerted"] = True
                                    with open(BEACON_FILE, "w") as bf:
                                        json.dump(bdata, bf)
                                    if self.bot:
                                        ch = self.bot.get_channel(target_cid)
                                        if not ch:
                                            try:
                                                ch = await self.bot.fetch_channel(target_cid)
                                            except Exception:
                                                ch = self.bot.get_channel(default_cid)
                                        if ch:
                                            p_text = bdata.get('prompt') or '(empty)'
                                            await _send_with_push_preview(ch, f"⚠️ **Wedge Alert:** Agent has been silent for >{int(silence/60)}m without output. Prompt: `{p_text}`")
                    except Exception:
                        pass

                # Bot Presence & Custom Status Monitor
                if BOT_STATUS_FILE.exists():
                    try:
                        mtime = BOT_STATUS_FILE.stat().st_mtime
                        if mtime > _last_bot_status_mtime:
                            _last_bot_status_mtime = mtime
                            busy = (
                                (br.active_proc is not None and br.active_proc.returncode is None) or
                                (br.ext_active_proc is not None and br.ext_active_proc.returncode is None) or
                                any(p is not None and getattr(p, "returncode", None) is None for p in list(getattr(br, "channel_active_procs", {}).values()))
                            )
                            if not busy and self.presence_fn:
                                await self.presence_fn()
                    except Exception:
                        pass

                # FORGE Supervisor Tick (Zero only): expire stale Decision Cards & dispatch completed SDK tasks via Outbox.
                # Under AGENT_ROLE=ivy, skip ForgeSupervisor entirely and only settle Ivy's completed SDK tasks.
                if in_ivy:
                    try:
                        from tools.task_settle import check_and_dispatch_completed_tasks
                        await asyncio.wait_for(asyncio.to_thread(check_and_dispatch_completed_tasks), timeout=8.0)
                    except Exception:
                        pass
                    await self.flush_outbox_queue()
                else:
                    try:
                        from tools.forge import forge_supervisor
                        await asyncio.wait_for(asyncio.to_thread(forge_supervisor.tick_sync), timeout=12.0)
                    except asyncio.TimeoutError:
                        print("[BridgeScheduler] Warning: forge_supervisor.tick_sync() timed out after 12s (offloaded thread)")
                    except Exception:
                        try:
                            from tools.task_settle import check_and_dispatch_completed_tasks
                            await asyncio.wait_for(asyncio.to_thread(check_and_dispatch_completed_tasks), timeout=8.0)
                        except Exception:
                            pass

                    # Outbox Queue Flusher (Cross-Channel Asynchronous Dispatch)
                    from tools.bridge_state import FORGE_CHANNEL_ID, is_vulcan_delegated
                    await self.flush_outbox_queue(
                        exclude_channels={FORGE_CHANNEL_ID} if is_vulcan_delegated() else None
                    )

                # Zero-downtime bridge reload trigger (legacy flag + monotonic ledger for Zero & Ivy)
                active_role = "ivy" if in_ivy else "zero"
                reload_flag = DATA_DIR / "reload_bridge.flag"
                pending_req = get_pending_reload_request(active_role, data_dir=DATA_DIR)
                if reload_flag.exists():
                    flag_age = 0
                    try:
                        flag_stat = reload_flag.stat()
                        flag_age = time.time() - flag_stat.st_mtime
                    except Exception:
                        pass
                    busy = self.is_busy_fn() if self.is_busy_fn else []
                    if not busy:
                        try:
                            reload_flag.unlink()
                        except Exception:
                            pass
                        if pending_req and pending_req.get("request_id"):
                            try:
                                mark_reload_request_applied(
                                    active_role,
                                    pending_req["request_id"],
                                    auto=False,
                                    data_dir=DATA_DIR,
                                )
                            except Exception:
                                pass
                        print(f"[Bridge] Reload flag detected (age={flag_age:.1f}s, bridge idle). Executing in-place reload...")
                        if self.reload_fn:
                            await self.reload_fn(None, initiator="scheduler", force=True, reason="Scheduler reload flag trigger")
                    else:
                        print(f"[Bridge] Reload flag detected (age={flag_age:.1f}s), but bridge is busy ({busy}). Deferring reload until idle...")
                elif pending_req:
                    await self._maybe_dispatch_ledger_reload(active_role, pending_req)
            except Exception as e:
                print(f"[BridgeScheduler] Error in loop: {e}")

            await asyncio.sleep(15)

