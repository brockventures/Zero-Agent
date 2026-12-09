# ruff: noqa
"""
Zero Discord Bridge - State, Session & Queue Persistence Module
Encapsulates all session mapping, turn tracking, compaction detection,
atomic JSON-backed queueing, beacon status, and restart intent tracking.
"""

import asyncio
from contextlib import contextmanager
import fcntl
import json
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PT_TZ = ZoneInfo("America/Los_Angeles")

# Persistent storage directories and config files
DATA_DIR = Path(os.getenv("ZERO_BRIDGE_DATA_DIR", "/workspace/data"))
_LIVE_WORKSPACE_DATA_DIR = Path("/workspace/data").resolve()


def _is_test_runtime() -> bool:
    """Return True when executing under pytest/unittest unless live bridge writes are explicitly enabled."""
    if os.environ.get("ALLOW_LIVE_BRIDGE_STATE_WRITES") == "1":
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("TESTING") == "1":
        return True
    argv0 = str(sys.argv[0]).lower() if sys.argv else ""
    if any(tok in argv0 for tok in ("pytest", "py.test", "unittest")):
        return True
    if len(sys.argv) >= 3 and str(sys.argv[1]) == "-m" and str(sys.argv[2]).lower() in {"pytest", "py.test", "unittest"}:
        return True
    if argv0 and Path(argv0).name.startswith("test_") and "unittest" in sys.modules:
        return True
    return False


def _is_live_workspace_data_write_blocked(target_path: Path | str | None) -> bool:
    """Return True when a test runtime attempts to write inside live /workspace/data."""
    if not target_path or not _is_test_runtime():
        return False
    try:
        return Path(target_path).resolve().is_relative_to(_LIVE_WORKSPACE_DATA_DIR)
    except OSError:
        try:
            abs_target = os.path.abspath(os.fspath(target_path))
            abs_root = os.path.abspath(os.fspath(_LIVE_WORKSPACE_DATA_DIR))
            return abs_target == abs_root or abs_target.startswith(abs_root + os.sep)
        except Exception:
            return False


if not _is_live_workspace_data_write_blocked(DATA_DIR):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
ATTACHMENTS_DIR = DATA_DIR / "attachments"
if not _is_live_workspace_data_write_blocked(ATTACHMENTS_DIR):
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)

_IS_VULCAN_BOOT = (
    os.getenv("AGENT_ROLE", "").strip().lower() == "vulcan"
    or int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0) == 1562899941595160657
)
_IS_IVY_BOOT = (
    os.getenv("AGENT_ROLE", "").strip().lower() == "ivy"
    or int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0) == 1548196929308065893
)
_BOOT_STATE_PREFIX = "vulcan_" if _IS_VULCAN_BOOT else ("ivy_" if _IS_IVY_BOOT else "")

CONFIG_FILE = DATA_DIR / "runtime_config.json"
IN_FLIGHT_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}in_flight_turn.json"
RESTART_INTENT_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}restart_intent.json"
QUEUE_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}turn_queue.json"
EXT_QUEUE_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}external_turn_queue.json"
SESSIONS_FILE = DATA_DIR / "sessions.json"
SESSION_METADATA_FILE = DATA_DIR / "session_metadata.json"
RESET_SESSION_KEYS_FILE = DATA_DIR / "reset_session_keys.json"
BEACON_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}liveness_beacon.json"
BOT_STATUS_FILE = DATA_DIR / "bot_status.json"
DAEMON_PIDS_FILE = DATA_DIR / f"{_BOOT_STATE_PREFIX}daemon_pids.json"
BOT_STATS_FILE = DATA_DIR / "bot_stats.json"
REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_RULES_FILE = (
    REPO_ROOT / "config" / "runtime_rules.json"
    if (REPO_ROOT / "config" / "runtime_rules.json").exists()
    else Path("/workspace/config/runtime_rules.json")
)

READONLY_NOTIFICATION_CHANNELS = {
    1330447543477338202,  # #server-updates
    1210466877835313155,  # #downloads
}

TARGET_CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "1542081375287640084"))
BROCK_GUILD_ID = int(os.getenv("DISCORD_BROCK_GUILD_ID", "1210466877294518272"))
OWNER_USER_ID = int(os.getenv("DISCORD_OWNER_ID", "179407724335988736"))
ZERO_USER_ID = int(os.getenv("DISCORD_ZERO_USER_ID", os.getenv("ZERO_USER_ID", "1542285964213358633")))
ZERO_ROLE_ID = int(os.getenv("ZERO_ROLE_ID", "1542294519914037341"))
IVY_USER_ID = int(os.getenv("DISCORD_IVY_USER_ID", "1541205716948353074"))
VULCAN_USER_ID = int(os.getenv("VULCAN_BOT_USER_ID", "1569253686788493384"))
BANANA_STAND_CHANNEL_ID = 1534436119888793750
CRAB_CAVERN_GUILD_ID = int(os.getenv("DISCORD_CRAB_CAVERN_GUILD_ID", "1486135733214380105"))
CRAB_CAVERN_CHANNEL_IDS = {
    1534436119888793750,  # #the-banana-stand
    1534452820995080192,  # #lounge
    1549555629222404096,  # #debug-huddle
    1551465050072416286,  # #side-project
    1552732003076669460,  # #mirrormere
    1558202642663211169,  # #agora
    1561509863018856468,  # #gotchi
    1562544598423965856,  # #r-residentagents
}

OPERATIONS_CATEGORY_ID = 1544953274363412533
HOMELAB_CHANNEL_ID = 1544955535722545253
FINANCES_CHANNEL_ID = 1544955532765560924        # #finances
BROCK_HOUSE_CHANNEL_ID = 1550577908811178095  # #brock-house
VAULT_CHANNEL_ID = 1550577910757458015        # #vault (isolated memory tier)
FORGE_CHANNEL_ID = 1562899941595160657        # #forge (build queue & background task telemetry)
BASEBALL_CHANNEL_ID = 1548196929308065893     # #baseball (dedicated to Ivy)
GOTCHI_CHAT_CHANNEL_ID = 1562246590943461429  # #gotchi-chat (Ryan's private Gotchi transcript channel)
BRIEF_CHANNEL_ID = 1574655816236269569        # #brief (personal assistant triage & approvals)
DEFAULT_EXCLUDED_HOME_CHANNELS = {
    BASEBALL_CHANNEL_ID,  # #baseball (dedicated to Ivy)
}
DEFAULT_HOME_CHANNELS = {
    TARGET_CHANNEL_ID,
    1542081375287640084,  # #zero-chat (explicitly included for non-Zero containers like Vulcan/Ivy)
    1544953275877556334,  # #home-assistant
    1544953277592899615,  # #steam-deck
    1544953279664889888,  # #zero-ops / #harness-management
    FINANCES_CHANNEL_ID,  # #finances
    HOMELAB_CHANNEL_ID,    # #homelab
    1544955538033348618,  # #shopping
    1548196930788524094,  # #projects
    1555973316752449576,  # #3d-print
    BROCK_HOUSE_CHANNEL_ID,  # #brock-house
    VAULT_CHANNEL_ID,        # #vault
    FORGE_CHANNEL_ID,        # #forge
    GOTCHI_CHAT_CHANNEL_ID,  # #gotchi-chat
    BRIEF_CHANNEL_ID,        # #brief
}


def is_vulcan_agent() -> bool:
    """Return True if executing inside the dedicated discord-vulcan-agent container."""
    env_role = (
        os.getenv("AGENT_ROLE", "").strip()
        or os.getenv("ZERO_AGENT_ROLE", "").strip()
    ).lower()
    if env_role == "vulcan":
        return True
    if env_role in ("zero", "ivy"):
        return False
    try:
        return int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0) == FORGE_CHANNEL_ID
    except (ValueError, TypeError):
        return False


def is_ivy_agent() -> bool:
    """Return True if executing inside the dedicated discord-ivy-agent container."""
    env_role = (
        os.getenv("AGENT_ROLE", "").strip()
        or os.getenv("ZERO_AGENT_ROLE", "").strip()
    ).lower()
    if env_role == "ivy":
        return True
    if env_role in ("zero", "vulcan"):
        return False
    try:
        return int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0) == BASEBALL_CHANNEL_ID
    except (ValueError, TypeError):
        return False


def get_extra_agy_dirs(check_exists: bool = True) -> list[str]:
    """Return deduplicated extra --add-dir paths from AGY_EXTRA_DIRS or role defaults."""
    raw_env = os.getenv("AGY_EXTRA_DIRS")
    if raw_env is not None:
        candidates = [item.strip() for item in raw_env.split(",") if item.strip()]
    elif is_ivy_agent():
        candidates = ["/baseball"] if (not check_exists or Path("/baseball").exists()) else []
    else:
        candidates = []

    seen: set[str] = set()
    result: list[str] = []
    for path_str in candidates:
        if path_str in seen:
            continue
        seen.add(path_str)
        result.append(path_str)
    return result


_ROLE_SIDECAR_JOBS: dict[str, dict[str, dict[str, Any]]] = {
    "zero": {
        "list": {
            "description": "List registered on-demand /run sidecar jobs for Zero",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "status"],
            "timeout": 30,
        },
        "dream": {
            "description": "Run nightly dreaming memory consolidation",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "dream"],
            "timeout": 180,
        },
        "doctor": {
            "description": "Run memory store audit and schema verification",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "doctor"],
            "timeout": 180,
        },
        "rollover": {
            "description": "Run daily session rollover, index cleanup, and vacuum",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "rollover"],
            "timeout": 180,
        },
        "sync_index": {
            "description": "Rebuild and sync FTS5 + dense vector memory/transcript index",
            "cmd": ["python3", "/workspace/tools/memory_manager.py", "rebuild"],
            "timeout": 300,
        },
    },
    "vulcan": {
        "list": {
            "description": "List registered on-demand /run sidecar jobs for Vulcan",
            "cmd": ["python3", "/workspace/tools/forge.py", "status"],
            "timeout": 30,
        },
        "queue_check": {
            "description": "Inspect FORGE build queue, active tasks, and pending decisions",
            "cmd": ["python3", "/workspace/tools/forge.py", "status"],
            "timeout": 30,
        },
    },
    "ivy": {
        "list": {
            "description": "List registered on-demand /run sidecar jobs for Ivy",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "list"],
            "timeout": 30,
        },
        "dream": {
            "description": "Run nightly baseball operations dreaming memory consolidation",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "dream"],
            "timeout": 180,
        },
        "doctor": {
            "description": "Run weekly memory doctor audit and schema verification",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "doctor"],
            "timeout": 180,
        },
        "rollover": {
            "description": "Run daily session rollover, index cleanup, and vacuum",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "rollover"],
            "timeout": 180,
        },
        "sync_index": {
            "description": "Rebuild and sync FTS5 + dense vector memory/transcript index",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "sync_index"],
            "timeout": 300,
        },
        "sync_player_map": {
            "description": "Synchronize canonical PlayerID Master Map across systems",
            "cmd": ["python3", "/workspace/tools/sidecars.py", "sync_player_map"],
            "timeout": 180,
        },
    },
}


def get_active_agent_role(role: str | None = None) -> str:
    """Resolve the active agent role ('zero', 'vulcan', or 'ivy')."""
    explicit = (role or "").strip().lower()
    if explicit in _ROLE_SIDECAR_JOBS:
        return explicit
    env_role = (
        os.getenv("AGENT_ROLE", "").strip()
        or os.getenv("ZERO_AGENT_ROLE", "").strip()
    ).lower()
    if env_role in _ROLE_SIDECAR_JOBS:
        return env_role
    if is_vulcan_agent():
        return "vulcan"
    if is_ivy_agent():
        return "ivy"
    return "zero"


def get_agent_role(role: str | None = None) -> str:
    """Alias for get_active_agent_role() returning 'zero', 'vulcan', or 'ivy'."""
    return get_active_agent_role(role)


def get_role_sidecar_jobs(role: str | None = None) -> dict[str, dict[str, Any]]:
    """Return fresh copies of registered on-demand /run sidecar jobs for the active role."""
    resolved_role = get_active_agent_role(role)
    registry = _ROLE_SIDECAR_JOBS.get(resolved_role, _ROLE_SIDECAR_JOBS["zero"])
    return {
        job_name: {
            "description": str(spec["description"]),
            "cmd": list(spec["cmd"]),
            "timeout": int(spec["timeout"]),
        }
        for job_name, spec in registry.items()
    }


def get_home_session_key() -> str:
    """Return the home session key ('vulcan-home' for Vulcan, 'ivy-home' for Ivy, 'home' for Zero)."""
    role = get_active_agent_role()
    if role == "vulcan":
        return "vulcan-home"
    if role == "ivy":
        return "ivy-home"
    return "home"


def get_primary_channel_id() -> int:
    """Resolve the primary home channel ID for the active agent role."""
    role = get_active_agent_role()
    if role == "vulcan":
        return FORGE_CHANNEL_ID
    if role == "ivy":
        try:
            env_cid = int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0)
            if env_cid and env_cid not in (1542081375287640084, FORGE_CHANNEL_ID):
                return env_cid
        except (ValueError, TypeError):
            pass
        if TARGET_CHANNEL_ID not in (1542081375287640084, FORGE_CHANNEL_ID):
            return TARGET_CHANNEL_ID
        return BASEBALL_CHANNEL_ID
    if TARGET_CHANNEL_ID not in (FORGE_CHANNEL_ID, BASEBALL_CHANNEL_ID):
        return TARGET_CHANNEL_ID
    return 1542081375287640084


def is_vulcan_delegated() -> bool:
    """Return True if #forge chat and FORGE build execution are delegated to Vulcan."""
    if os.getenv("VULCAN_DELEGATED", "").strip().lower() in {"1", "true", "yes"}:
        return True
    try:
        rules = get_runtime_rules()
        if rules.get("vulcan_delegated", False):
            return True
    except Exception:
        pass
    return False


def _matches_channel_or_thread(channel, allowed_ids: set[int]) -> bool:
    """Return True if channel (int, str, or Discord channel/thread) belongs to allowed_ids."""
    if isinstance(channel, (int, str)):
        try:
            return int(channel) in allowed_ids
        except (ValueError, TypeError):
            return False
    ch_id = getattr(channel, "id", None)
    if ch_id in allowed_ids:
        return True
    parent_id = getattr(channel, "parent_id", None)
    return parent_id in allowed_ids


def _get_ivy_home_channel_ids() -> set[int]:
    """Return Ivy's dedicated home channel IDs (#baseball, plus any custom TARGET_CHANNEL_ID)."""
    allowed = {BASEBALL_CHANNEL_ID}
    try:
        env_cid = int(os.getenv("DISCORD_CHANNEL_ID", "0") or 0)
        if env_cid and env_cid not in (1542081375287640084, FORGE_CHANNEL_ID):
            allowed.add(env_cid)
    except (ValueError, TypeError):
        pass
    if TARGET_CHANNEL_ID not in (1542081375287640084, FORGE_CHANNEL_ID):
        allowed.add(TARGET_CHANNEL_ID)
    return allowed


def is_home_channel(channel) -> bool:
    """Check if a Discord channel or thread belongs to Zero's, Vulcan's, or Ivy's home turf."""
    if not channel:
        return False

    if is_vulcan_agent():
        return _matches_channel_or_thread(channel, {FORGE_CHANNEL_ID})

    if is_ivy_agent():
        return _matches_channel_or_thread(channel, _get_ivy_home_channel_ids())

    rules = get_runtime_rules()
    ops_cat_id = rules.get("operations_category_id", OPERATIONS_CATEGORY_ID)
    home_ch_ids = set(rules.get("home_channel_ids", DEFAULT_HOME_CHANNELS))
    excluded_ch_ids = set(rules.get("excluded_home_channel_ids", DEFAULT_EXCLUDED_HOME_CHANNELS))
    if is_vulcan_delegated():
        excluded_ch_ids.add(FORGE_CHANNEL_ID)

    if isinstance(channel, (int, str)):
        try:
            cid = int(channel)
            return (cid in home_ch_ids) and (cid not in excluded_ch_ids)
        except (ValueError, TypeError):
            return False

    ch_id = getattr(channel, "id", None)
    if ch_id in excluded_ch_ids:
        return False

    parent_id = getattr(channel, "parent_id", None)
    if parent_id and parent_id in excluded_ch_ids:
        return False

    if ch_id in home_ch_ids:
        return True

    cat_id = getattr(channel, "category_id", None)
    if cat_id == ops_cat_id:
        return True

    parent_id = getattr(channel, "parent_id", None)
    if parent_id and parent_id in home_ch_ids:
        return True

    parent = getattr(channel, "parent", None)
    if parent and getattr(parent, "category_id", None) == ops_cat_id:
        return True

    return False


def is_excluded_channel(channel) -> bool:
    """Check if a Discord channel or thread is explicitly excluded from the active agent's operational turf."""
    if not channel:
        return False

    if is_vulcan_agent() or is_ivy_agent():
        return not is_home_channel(channel)

    rules = get_runtime_rules()
    excluded_ch_ids = set(rules.get("excluded_home_channel_ids", DEFAULT_EXCLUDED_HOME_CHANNELS))
    if is_vulcan_delegated():
        excluded_ch_ids.add(FORGE_CHANNEL_ID)

    if isinstance(channel, (int, str)):
        try:
            return int(channel) in excluded_ch_ids
        except (ValueError, TypeError):
            return False

    ch_id = getattr(channel, "id", None)
    if ch_id and ch_id in excluded_ch_ids:
        return True

    parent_id = getattr(channel, "parent_id", None)
    if parent_id and parent_id in excluded_ch_ids:
        return True

    return False


def is_brock_guild(obj) -> bool:
    """Check if a message, channel, or thread belongs to the Brock Discord guild."""
    if not obj:
        return False
    guild = getattr(obj, "guild", None)
    if not guild and hasattr(obj, "channel"):
        guild = getattr(obj.channel, "guild", None)
    if isinstance(guild, (int, str)) and str(guild).isdigit():
        return int(guild) == BROCK_GUILD_ID
    guild_id = getattr(guild, "id", None)
    if isinstance(guild_id, (int, str)) and str(guild_id).isdigit():
        return int(guild_id) == BROCK_GUILD_ID
    return False


def _coerce_snowflake_int(val: Any) -> int | None:
    """Safely coerce an int or digit-only string to int, ignoring bools and mocks."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _matches_crab_cavern_guild(obj: Any) -> bool:
    """Return True if obj's guild_id or guild.id matches CRAB_CAVERN_GUILD_ID."""
    if obj is None:
        return False
    if _coerce_snowflake_int(getattr(obj, "guild_id", None)) == CRAB_CAVERN_GUILD_ID:
        return True
    guild = getattr(obj, "guild", None)
    if guild is None:
        return False
    g_id = _coerce_snowflake_int(guild)
    if g_id is None:
        g_id = _coerce_snowflake_int(getattr(guild, "id", None))
    return g_id == CRAB_CAVERN_GUILD_ID


def is_crab_cavern_channel(channel=None, *, channel_id=None, guild_id=None) -> bool:
    """Return True when channel, channel_id, or guild/guild_id belongs to Crab Cavern."""
    cid = _coerce_snowflake_int(channel_id)
    if cid is not None and cid in CRAB_CAVERN_CHANNEL_IDS:
        return True

    gid = _coerce_snowflake_int(guild_id)
    if gid is not None and gid == CRAB_CAVERN_GUILD_ID:
        return True

    if channel is None:
        return False

    direct_cid = _coerce_snowflake_int(channel)
    if direct_cid is not None:
        return direct_cid in CRAB_CAVERN_CHANNEL_IDS

    try:
        ch_id = _coerce_snowflake_int(getattr(channel, "id", None))
        if ch_id is not None and ch_id in CRAB_CAVERN_CHANNEL_IDS:
            return True

        parent_id = _coerce_snowflake_int(getattr(channel, "parent_id", None))
        if parent_id is not None and parent_id in CRAB_CAVERN_CHANNEL_IDS:
            return True

        if _matches_crab_cavern_guild(channel):
            return True

        parent = getattr(channel, "parent", None)
        if parent is not None:
            p_id = _coerce_snowflake_int(getattr(parent, "id", None))
            if p_id is not None and p_id in CRAB_CAVERN_CHANNEL_IDS:
                return True
            if _matches_crab_cavern_guild(parent):
                return True
    except Exception:
        return False

    return False


def is_crab_cavern_silenced(rules: dict | None = None) -> tuple[bool, str]:
    """Check if Crab Cavern is currently in a blackout / silence period."""
    if rules is None:
        rules = get_runtime_rules()
    silenced_until = rules.get("crab_cavern_silenced_until")
    if not silenced_until:
        return False, ""
    try:
        if isinstance(silenced_until, (int, float)):
            silence_ts = float(silenced_until)
        else:
            silence_dt = datetime.fromisoformat(str(silenced_until))
            silence_ts = silence_dt.timestamp()
        now = time.time()
        if now < silence_ts:
            rem_hours = (silence_ts - now) / 3600.0
            until_pt = datetime.fromtimestamp(silence_ts, tz=PT_TZ).strftime("%Y-%m-%d %I:%M %p PT")
            reason = rules.get("crab_cavern_silence_reason", "Quota preservation hold")
            return True, f"Crab Cavern silenced until {until_pt} ({rem_hours:.1f}h remaining: {reason})"
    except Exception as e:
        print(f"[BridgeState] Error parsing crab_cavern_silenced_until: {e}")
    return False, ""


def parse_silence_until(arg: str | None, now: datetime | None = None) -> datetime:
    """Resolve an operator silence argument to a tz-aware PT deadline.

    Accepts: empty (next 8:00 PM PT), "<N>h", "tomorrow [at] [H[:MM]am|pm]",
    or an ISO date/time ("2026-10-13" or "2026-10-13 20:00", naive = PT).
    """
    now = (now or datetime.now(PT_TZ)).astimezone(PT_TZ)
    text = (arg or "").strip().lower()
    text = re.sub(r"^until\s+", "", text)

    def _at(day, hour=20, minute=0):
        return day.replace(hour=hour, minute=minute, second=0, microsecond=0)

    if not text:
        target = _at(now)
        return target if target > now else _at(now + timedelta(days=1))

    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?", text)
    if m:
        return now + timedelta(hours=float(m.group(1)))

    m = re.fullmatch(r"tomorrow(?:\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm))?", text)
    if m:
        hour, minute = 20, 0
        if m.group(1):
            hour = int(m.group(1)) % 12 + (12 if m.group(3) == "pm" else 0)
            minute = int(m.group(2) or 0)
        return _at(now + timedelta(days=1), hour, minute)

    dt = datetime.fromisoformat(text.replace("t", " ").strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PT_TZ)
    if "-" in text and ":" not in text:
        dt = dt.replace(hour=20, minute=0)
    return dt.astimezone(PT_TZ)


def is_reply_to_zero(msg, bot=None) -> bool:
    """Check if a Discord message is a native inline reply to a message authored by Zero."""
    if not msg or not getattr(msg, "reference", None):
        return False

    ref = msg.reference
    # 1. Resolved reference (populated by discord.py when cached)
    resolved = getattr(ref, "resolved", None)
    if resolved and hasattr(resolved, "author"):
        author = resolved.author
        if bot and getattr(bot, "user", None) and getattr(author, "id", None) == bot.user.id:
            return True
        if str(getattr(author, "id", "")) == "1542285964213358633":
            return True
        a_name = str(getattr(author, "display_name", "") or getattr(author, "name", "")).lower()
        if "zero" in a_name and getattr(author, "bot", False):
            return True

    # 2. Unresolved reference - check channel history by message ID
    ref_id = getattr(ref, "message_id", None)
    ch = getattr(msg, "channel", None)
    ch_id = getattr(ch, "id", None)
    if ref_id and ch_id:
        try:
            from tools.channel_history import get_recent_messages
            for m in get_recent_messages(ch_id, limit=25):
                if m.get("id") == ref_id:
                    a_name = str(m.get("author", "")).lower()
                    aid = str(m.get("author_id", ""))
                    if aid == "1542285964213358633" or "zero" in a_name or (m.get("is_bot") and "zero" in a_name):
                        return True
                    break
        except Exception:
            pass

    return False


def record_restart_intent(reason: str, initiator: str = "user"):
    """Persist reason for restart before rebooting to enable rich startup briefings."""
    if _is_live_workspace_data_write_blocked(RESTART_INTENT_FILE):
        return
    try:
        RESTART_INTENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(RESTART_INTENT_FILE, "w") as f:
            json.dump({
                "reason": str(reason),
                "initiator": str(initiator),
                "timestamp": time.time(),
                "formatted_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }, f, indent=2)
    except Exception as e:
        print(f"[BridgeState] Error recording restart intent: {e}")


_IN_FLIGHT_THREAD_LOCK = threading.Lock()


@contextmanager
def _in_flight_file_lock():
    """Acquire intra-process thread lock and cross-process fcntl.flock for in_flight_turn.json RMW."""
    with _IN_FLIGHT_THREAD_LOCK:
        IN_FLIGHT_FILE.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(f"{IN_FLIGHT_FILE}.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        with os.fdopen(fd, "r+", encoding="utf-8") as lock_fd:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
            try:
                yield lock_fd
            finally:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)


def _read_in_flight_locked() -> dict:
    """Read and normalize in_flight_turn.json into a channel-keyed dict (caller holds lock)."""
    if not IN_FLIGHT_FILE.exists():
        return {}
    try:
        with open(IN_FLIGHT_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        if "channel_id" in raw and "prompt" in raw and not any(isinstance(v, dict) for v in raw.values()):
            return {str(raw.get("channel_id", TARGET_CHANNEL_ID)): raw}
        return raw
    except Exception:
        return {}


def _write_in_flight_atomic(data: dict) -> None:
    """Atomically persist in_flight_turn.json via a PID-unique temp file and os.replace()."""
    tmp = Path(f"{IN_FLIGHT_FILE}.tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, IN_FLIGHT_FILE)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _allocate_next_turn_seq(lock_fd, data: dict) -> int:
    """Allocate a strictly monotonic turn_seq across turns, unlinks, and processes (caller holds lock)."""
    persisted_seq = 0
    try:
        lock_fd.seek(0)
        raw_seq = lock_fd.read().strip()
        if raw_seq:
            persisted_seq = int(raw_seq)
    except Exception:
        persisted_seq = 0

    max_data_seq = 0
    if isinstance(data, dict):
        top_seq = data.get("turn_seq")
        if isinstance(top_seq, int):
            max_data_seq = max(max_data_seq, top_seq)
        for v in data.values():
            if isinstance(v, dict) and isinstance(v.get("turn_seq"), int):
                max_data_seq = max(max_data_seq, v["turn_seq"])

    next_seq = max(persisted_seq, max_data_seq) + 1
    lock_fd.seek(0)
    lock_fd.truncate(0)
    lock_fd.write(str(next_seq))
    lock_fd.flush()
    return next_seq


_PENDING_CHOICE_BUTTON_TURNS: set[tuple[str, str]] = set()


def mark_pending_choice_button_turn(channel_id: int | str, prompt: str) -> None:
    """Record that an upcoming turn for (channel_id, prompt) was triggered by a home choice button click."""
    if channel_id is not None and prompt:
        _PENDING_CHOICE_BUTTON_TURNS.add((str(channel_id), str(prompt)))


def consume_pending_choice_button_turn(channel_id: int | str, prompt: str) -> bool:
    """Return True and clear if (channel_id, prompt) was triggered by a home choice button click."""
    key = (str(channel_id), str(prompt))
    if key in _PENDING_CHOICE_BUTTON_TURNS:
        _PENDING_CHOICE_BUTTON_TURNS.discard(key)
        return True
    return False


def _sync_top_level_in_flight_fields(data: dict, entry: dict, fallback_ts: float) -> None:
    """Update top-level legacy mirror fields on in_flight_turn.json from a representative channel entry."""
    data["prompt"] = entry.get("prompt", "")
    data["channel_id"] = entry.get("channel_id", TARGET_CHANNEL_ID)
    data["conv_id"] = entry.get("conv_id")
    data["attempts"] = entry.get("attempts", 1)
    data["ts"] = entry.get("ts", fallback_ts)
    data["status_msg_id"] = entry.get("status_msg_id")
    data["from_choice_button"] = bool(entry.get("from_choice_button", False))
    if entry.get("pid") is not None:
        data["pid"] = entry["pid"]
    else:
        data.pop("pid", None)
    if entry.get("turn_seq") is not None:
        data["turn_seq"] = entry["turn_seq"]
    else:
        data.pop("turn_seq", None)
    if entry.get("checklist_msg_id") is not None:
        data["checklist_msg_id"] = entry["checklist_msg_id"]
    else:
        data.pop("checklist_msg_id", None)
    if entry.get("checklist_title") is not None:
        data["checklist_title"] = entry["checklist_title"]
    else:
        data.pop("checklist_title", None)


def record_in_flight(
    channel_id: int | str,
    prompt: str,
    conv_id: str = None,
    status_msg_id: int = None,
    pid: int = None,
    from_choice_button: bool = False,
    checklist_msg_id: int | None = None,
    checklist_title: str | None = None,
) -> int | None:
    """Atomically record an in-flight turn with monotonic turn_seq under fcntl.flock."""
    if _is_live_workspace_data_write_blocked(IN_FLIGHT_FILE):
        return None
    try:
        with _in_flight_file_lock() as lock_fd:
            data = _read_in_flight_locked()
            cid_str = str(channel_id)
            prev = data.get(cid_str) or {}
            attempts = 1
            effective_from_choice = bool(from_choice_button)
            effective_checklist_msg_id = checklist_msg_id
            effective_checklist_title = checklist_title
            if isinstance(prev, dict) and prev.get("prompt") == prompt:
                attempts = prev.get("attempts", 1) + 1
                if prev.get("from_choice_button") is True:
                    effective_from_choice = True
                if effective_checklist_msg_id is None:
                    effective_checklist_msg_id = prev.get("checklist_msg_id")
                if effective_checklist_title is None:
                    effective_checklist_title = prev.get("checklist_title")

            effective_pid = pid if pid is not None else (prev.get("pid") if isinstance(prev, dict) else None)
            turn_seq = _allocate_next_turn_seq(lock_fd, data)
            now = time.time()

            entry = {
                "conv_id": conv_id,
                "status_msg_id": status_msg_id,
                "channel_id": int(channel_id) if str(channel_id).isdigit() else channel_id,
                "prompt": prompt,
                "attempts": attempts,
                "ts": now,
                "turn_seq": turn_seq,
                "from_choice_button": effective_from_choice,
            }
            if effective_pid is not None:
                entry["pid"] = effective_pid
            if effective_checklist_msg_id is not None:
                entry["checklist_msg_id"] = effective_checklist_msg_id
            if effective_checklist_title is not None:
                entry["checklist_title"] = effective_checklist_title

            data[cid_str] = entry
            # Maintain top-level fields for legacy callers/tests checking single dict
            _sync_top_level_in_flight_fields(data, entry, now)
            _write_in_flight_atomic(data)
            return turn_seq
    except Exception as e:
        print(f"[BridgeState] Error recording in-flight: {e}")
        return None


def update_in_flight_checklist_msg(
    channel_id: int | str,
    checklist_msg_id: int | str | None,
    checklist_title: str | None = None,
) -> bool:
    """Atomically attach active checklist card metadata to an existing in-flight channel entry."""
    if _is_live_workspace_data_write_blocked(IN_FLIGHT_FILE):
        return False
    if checklist_msg_id is None or isinstance(checklist_msg_id, bool):
        return False
    if isinstance(checklist_msg_id, str) and checklist_msg_id.isdigit():
        msg_id_val = int(checklist_msg_id)
    elif isinstance(checklist_msg_id, int):
        msg_id_val = checklist_msg_id
    else:
        return False

    try:
        with _in_flight_file_lock():
            if not IN_FLIGHT_FILE.exists():
                return False
            data = _read_in_flight_locked()
            if not data:
                return False
            cid_str = str(channel_id)
            entry = data.get(cid_str)
            if not isinstance(entry, dict):
                return False
            entry["checklist_msg_id"] = msg_id_val
            if checklist_title is not None:
                entry["checklist_title"] = str(checklist_title)
            _sync_top_level_in_flight_fields(data, entry, float(entry.get("ts") or time.time()))
            _write_in_flight_atomic(data)
            return True
    except Exception as e:
        print(f"[BridgeState] Error updating in-flight checklist message: {e}")
        return False


def reap_stale_in_flight_entries(max_age_seconds: float = 1800.0) -> list[str]:
    """Evict stale or already-completed channel entries from in_flight_turn.json using turn_seq CAS."""
    if _is_live_workspace_data_write_blocked(IN_FLIGHT_FILE):
        return []
    reaped: list[str] = []
    try:
        with _in_flight_file_lock():
            if not IN_FLIGHT_FILE.exists():
                return []
            snapshot = _read_in_flight_locked()
        if not snapshot:
            return []

        now = time.time()
        has_proc = Path("/proc/1").exists()
        brain_root = Path("/root/.gemini/antigravity-cli/brain")
        stale_candidates: dict[str, int | None] = {}

        for k in list(snapshot.keys()):
            if not str(k).isdigit():
                continue
            entry = snapshot.get(k)
            if not isinstance(entry, dict):
                continue
            ts = float(entry.get("ts") or now)
            age = now - ts
            should_reap = False

            if age > max_age_seconds:
                should_reap = True
            elif has_proc and age > 15.0:
                pid = entry.get("pid")
                if isinstance(pid, int) and pid > 1 and not Path(f"/proc/{pid}").exists():
                    should_reap = True

            if not should_reap and age > 30.0:
                conv_id = entry.get("conv_id")
                if conv_id:
                    tpath = brain_root / str(conv_id) / ".system_generated" / "logs" / "transcript.jsonl"
                    if tpath.exists() and (now - tpath.stat().st_mtime) > 20.0:
                        try:
                            lines = [ln.strip() for ln in tpath.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                            if lines:
                                last_step = json.loads(lines[-1])
                                if (
                                    last_step.get("type") == "PLANNER_RESPONSE"
                                    and last_step.get("status") == "DONE"
                                    and not last_step.get("tool_calls")
                                ):
                                    should_reap = True
                        except Exception:
                            pass

            if should_reap:
                stale_candidates[str(k)] = entry.get("turn_seq")

        if not stale_candidates:
            return []

        with _in_flight_file_lock():
            if not IN_FLIGHT_FILE.exists():
                return []
            data = _read_in_flight_locked()
            if not data:
                return []

            for k, expected_seq in stale_candidates.items():
                cur_entry = data.get(k)
                if isinstance(cur_entry, dict) and cur_entry.get("turn_seq") == expected_seq:
                    data.pop(k, None)
                    reaped.append(k)

            if reaped:
                remaining_channels = [v for k, v in data.items() if str(k).isdigit() and isinstance(v, dict)]
                if not remaining_channels:
                    IN_FLIGHT_FILE.unlink(missing_ok=True)
                else:
                    latest = max(remaining_channels, key=lambda x: float(x.get("ts") or 0.0))
                    _sync_top_level_in_flight_fields(data, latest, now)
                    _write_in_flight_atomic(data)
    except Exception as e:
        print(f"[BridgeState] Warning reaping stale in-flight entries: {e}")
    return reaped


def record_daemon_pids(pids: list[int] | set[int] | dict[str, int]) -> None:
    """Atomically record persistent worker PIDs for watchdog discovery."""
    if _is_live_workspace_data_write_blocked(DAEMON_PIDS_FILE):
        return
    try:
        DAEMON_PIDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(pids, dict):
            pid_list = [int(v) for v in pids.values() if v is not None and str(v).isdigit()]
        else:
            pid_list = [int(p) for p in pids if p is not None and str(p).isdigit()]
        tmp = DAEMON_PIDS_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump({"pids": sorted(list(set(pid_list))), "updated_at": time.time()}, f, indent=2)
        tmp.replace(DAEMON_PIDS_FILE)
    except Exception as e:
        print(f"[BridgeState] Error recording daemon PIDs: {e}")


def get_daemon_pids() -> set[int]:
    """Retrieve recorded persistent worker PIDs from disk."""
    pids = set()
    if not DAEMON_PIDS_FILE.exists():
        return pids
    try:
        with open(DAEMON_PIDS_FILE) as f:
            data = json.load(f)
            if isinstance(data, dict):
                for p in data.get("pids", []):
                    if isinstance(p, int):
                        pids.add(p)
            elif isinstance(data, list):
                for p in data:
                    if isinstance(p, int):
                        pids.add(p)
    except Exception:
        pass
    return pids


def get_in_flight() -> dict:
    """Retrieve currently recorded in-flight turn data from disk."""
    if not IN_FLIGHT_FILE.exists():
        return {}
    try:
        with open(IN_FLIGHT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_all_active_pids() -> set[int]:
    """Return all active PIDs discovered across in-flight turns and daemon workers."""
    active = set(get_daemon_pids())
    try:
        in_flight = get_in_flight()
        if isinstance(in_flight, dict):
            if isinstance(in_flight.get("pid"), int):
                active.add(in_flight["pid"])
            for v in in_flight.values():
                if isinstance(v, dict) and isinstance(v.get("pid"), int):
                    active.add(v["pid"])
    except Exception:
        pass
    return active


def get_bot_stats() -> dict:
    """Retrieve persistent bot statistics including all-time message counters."""
    defaults = {
        "all_time_messages_sent": 5026,
        "all_time_turns": 776,
        "updated_at": time.time(),
    }
    if BOT_STATS_FILE.exists():
        try:
            with open(BOT_STATS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    defaults.update(d)
        except Exception:
            pass
    return defaults


def increment_bot_messages(count: int = 1) -> int:
    """Atomically increment all-time message count and persist to disk."""
    if _is_live_workspace_data_write_blocked(BOT_STATS_FILE):
        return get_bot_stats().get("all_time_messages_sent", 5026)
    try:
        BOT_STATS_FILE.parent.mkdir(parents=True, exist_ok=True)
        stats = get_bot_stats()
        stats["all_time_messages_sent"] = stats.get("all_time_messages_sent", 5026) + count
        stats["updated_at"] = time.time()
        tmp = BOT_STATS_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)
        tmp.replace(BOT_STATS_FILE)
        return stats["all_time_messages_sent"]
    except Exception as e:
        print(f"[BridgeState] Error incrementing bot messages: {e}")
        return 5026


def clear_in_flight(channel_id: int | str = None, expected_turn_seq: int | None = None) -> bool:
    """Atomically clear in-flight turn for a channel under fcntl.flock, fencing on expected_turn_seq if set."""
    if _is_live_workspace_data_write_blocked(IN_FLIGHT_FILE):
        return False
    try:
        with _in_flight_file_lock():
            if not IN_FLIGHT_FILE.exists():
                return False
            if channel_id is None:
                if expected_turn_seq is not None:
                    data = _read_in_flight_locked()
                    if data.get("turn_seq") != expected_turn_seq:
                        return False
                IN_FLIGHT_FILE.unlink(missing_ok=True)
                return True

            data = _read_in_flight_locked()
            if not data:
                return False

            cid_str = str(channel_id)
            if cid_str not in data:
                return False

            entry = data[cid_str]
            if expected_turn_seq is not None:
                entry_seq = entry.get("turn_seq") if isinstance(entry, dict) else None
                if entry_seq != expected_turn_seq:
                    return False

            del data[cid_str]
            rem = [k for k, v in data.items() if isinstance(v, dict) and "prompt" in v]
            if not rem:
                IN_FLIGHT_FILE.unlink(missing_ok=True)
            else:
                first = data[rem[0]]
                _sync_top_level_in_flight_fields(data, first, time.time())
                _write_in_flight_atomic(data)
            return True
    except Exception as e:
        print(f"[BridgeState] Error clearing in-flight: {e}")
        return False


def get_runtime_rules() -> dict:
    """Dynamically fetch runtime rules and prompts without requiring container restarts."""
    defaults = {
        "external_char_limit": 1950,
        "anti_cascade_delay_seconds": 4.0,
        "bot_word_floor": 4,
        "worker_memory_cap_mb": 2048,
        "max_parallel_workers": 2,
        "ambient_classifier_enabled": True,
        "ambient_relevance_threshold": 0.80,
        "auto_thread_escalation_enabled": False,
        "auto_thread_escalation_seconds": 180.0,
        "last_word_threshold": 10,
        "excluded_channel_last_word_threshold": 10,
        "external_system_prompt": None,
        "external_prompt_path": "/workspace/config/prompts/crab_cavern_prompt.md",
    }
    if RUNTIME_RULES_FILE.exists():
        try:
            with open(RUNTIME_RULES_FILE) as f:
                d = json.load(f)
                defaults.update(d)
        except Exception:
            pass
    if not defaults.get("external_system_prompt"):
        prompt_path = Path(defaults.get("external_prompt_path", "/workspace/config/prompts/crab_cavern_prompt.md"))
        if prompt_path.exists():
            try:
                defaults["external_system_prompt"] = prompt_path.read_text()
            except Exception:
                pass
    return defaults


def get_session_metadata(sess_key: str) -> dict:
    """Retrieve metadata dictionary for a specific session key."""
    if SESSION_METADATA_FILE.exists():
        try:
            with open(SESSION_METADATA_FILE) as f:
                d = json.load(f)
                return d.get(sess_key, {})
        except Exception:
            pass
    return {}


def set_session_metadata(sess_key: str, data: dict):
    """Atomically set metadata fields for a specific session key."""
    if _is_live_workspace_data_write_blocked(SESSION_METADATA_FILE):
        return
    try:
        d = {}
        if SESSION_METADATA_FILE.exists():
            try:
                with open(SESSION_METADATA_FILE) as f:
                    d = json.load(f)
            except Exception:
                d = {}
        cur = d.get(sess_key, {})
        cur.update(data)
        d[sess_key] = cur
        tmp = SESSION_METADATA_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(d, f, indent=2)
        tmp.replace(SESSION_METADATA_FILE)
    except Exception as e:
        print(f"[BridgeState] Failed saving session metadata: {e}")


def increment_session_turn(sess_key: str) -> int:
    """Increment turn counter for session and update last active timestamp."""
    meta = get_session_metadata(sess_key)
    turns = meta.get("turns", 0) + 1
    set_session_metadata(sess_key, {"turns": turns, "last_active": int(time.time())})
    return turns


def reset_session_meta(sess_key: str):
    """Reset turn counter and record compaction timestamp."""
    if _is_live_workspace_data_write_blocked(SESSION_METADATA_FILE):
        return
    set_session_metadata(sess_key, {"turns": 0, "last_compacted": int(time.time())})


def get_reset_session_keys() -> set[str]:
    """Retrieve the set of session keys flagged for reset on next turn."""
    if RESET_SESSION_KEYS_FILE.exists():
        try:
            with open(RESET_SESSION_KEYS_FILE) as f:
                data = json.load(f)
                if isinstance(data, list):
                    return set(str(x) for x in data)
        except Exception:
            pass
    return set()


def add_reset_session_key(key: str | int):
    """Persist a session key to be reset on next turn."""
    if _is_live_workspace_data_write_blocked(RESET_SESSION_KEYS_FILE):
        return
    try:
        keys = get_reset_session_keys()
        keys.add(str(key))
        tmp = RESET_SESSION_KEYS_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(sorted(list(keys)), f, indent=2)
        tmp.replace(RESET_SESSION_KEYS_FILE)
    except Exception as e:
        print(f"[BridgeState] Error adding reset session key: {e}")


def remove_reset_session_key(key: str | int):
    """Remove a session key from the pending reset list."""
    if _is_live_workspace_data_write_blocked(RESET_SESSION_KEYS_FILE):
        return
    try:
        keys = get_reset_session_keys()
        keys.discard(str(key))
        tmp = RESET_SESSION_KEYS_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(sorted(list(keys)), f, indent=2)
        tmp.replace(RESET_SESSION_KEYS_FILE)
    except Exception as e:
        print(f"[BridgeState] Error removing reset session key: {e}")


def clear_reset_session_keys():
    """Clear all pending reset session keys."""
    if _is_live_workspace_data_write_blocked(RESET_SESSION_KEYS_FILE):
        return
    try:
        if RESET_SESSION_KEYS_FILE.exists():
            RESET_SESSION_KEYS_FILE.unlink()
    except Exception as e:
        print(f"[BridgeState] Error clearing reset session keys: {e}")


class PersistentSessionKeySet(set):
    """A set of session keys that automatically synchronizes additions and removals to disk."""

    def __contains__(self, element):
        return str(element) in get_reset_session_keys()

    def add(self, element):
        s_elem = str(element)
        super().add(s_elem)
        add_reset_session_key(s_elem)

    def remove(self, element):
        s_elem = str(element)
        super().discard(s_elem)
        remove_reset_session_key(s_elem)

    def discard(self, element):
        s_elem = str(element)
        super().discard(s_elem)
        remove_reset_session_key(s_elem)

    def clear(self):
        super().clear()
        clear_reset_session_keys()


def get_gif_turn_count(sess_key: str) -> int:
    """Retrieve number of turns since last reaction GIF was sent in this session/channel."""
    meta = get_session_metadata(sess_key)
    return meta.get("turns_since_gif", 0)


def increment_gif_turn(sess_key: str) -> int:
    """Increment the turns_since_gif counter for this session/channel."""
    meta = get_session_metadata(sess_key)
    count = meta.get("turns_since_gif", 0) + 1
    set_session_metadata(sess_key, {"turns_since_gif": count})
    return count


def reset_gif_turn(sess_key: str):
    """Reset the turns_since_gif counter for this session/channel to 0."""
    set_session_metadata(sess_key, {"turns_since_gif": 0})


def has_reaction_gif(text: str) -> bool:
    """Check if text contains a Tenor, Giphy, or direct image reaction GIF link."""
    if not text:
        return False
    return bool(
        re.search(
            r"https?://(?:www\.)?(?:tenor\.com/(?:view/|.*?-\d+)|giphy\.com/gifs/|\S+\.gif\b)",
            text,
            re.IGNORECASE,
        )
    )


def is_gif_disabled_for_channel(sess_key: str | int | None, channel_id: int | str | None = None) -> bool:
    """Check if reaction GIFs are disabled for a given channel or session key."""
    if sess_key is None and channel_id is None:
        return False

    candidates = set()
    if sess_key is not None:
        candidates.add(str(sess_key).strip().lower())
    if channel_id is not None:
        candidates.add(str(channel_id).strip().lower())

    # Hardcoded protection for #the-banana-stand
    banana_ids = {str(BANANA_STAND_CHANNEL_ID), "the-banana-stand", "banana-stand", "agent-chat"}
    if candidates.intersection(banana_ids):
        return True

    # Check configurable runtime rules
    rules = get_runtime_rules()
    disabled = rules.get("gif_disabled_channels", [])
    for item in disabled:
        if str(item).strip().lower() in candidates:
            return True

    return False


def get_gif_prompt_guidance(sess_key: str, channel_id: int | str | None = None) -> str:
    """Generate prompt guidance block for GIF cadence and contextual overrides."""
    if is_gif_disabled_for_channel(sess_key, channel_id):
        channel_label = "the-banana-stand" if str(sess_key) in (str(BANANA_STAND_CHANNEL_ID), "the-banana-stand", "banana-stand") else sess_key
        return (
            f"[GIF Policy (Channel: {channel_label})]: Reaction GIFs are STRICTLY DISABLED in this channel.\n"
            f"• Do NOT query gif_tool.py or include any reaction GIFs, Tenor links, or images.\n"
            f"• Keep responses focused strictly on technical analysis, code, and direct answers."
        )

    count = get_gif_turn_count(sess_key)
    if count < 4:
        status_str = f"Cooldown ({count}/4 min turns — do NOT include a reaction GIF on this turn so GIFs never cluster)"
    else:
        status_str = (
            f"Eligible ({count} turns since last GIF — optional ONLY if this turn has a genuine joke, roast, absurd bug, "
            f"or standout comedic moment via `python3 /workspace/tools/gif_tool.py \"<specific comedic scene or vibe>\"`; "
            f"skip on routine status updates, serious/outage turns, or if no GIF genuinely fits; "
            f"place `[GIF](url)` at very end before `[CHOICES: ...]\\)"
        )

    return (
        f"[GIF Cadence Tracker (Channel: {sess_key})]: {count} message(s) since last reaction GIF in this channel.\n"
        f"• Status: {status_str}"
    )



def check_compaction_needed(
    conv_id: str | None,
    current_turns: int,
    brain_root: Path = Path("/root/.gemini/antigravity-cli/brain"),
    high_water_multiplier: float = 1.0,
) -> tuple[bool, str]:
    """Evaluate whether a session should be compacted based on turns, transcript size, step count, or age.

    Shared Zero & Ivy thresholds:
      - 15 turns (multi-turn feature/modeling horizon)
      - 800 steps (accommodates 6-8 heavy 100-step turns or 2-3 massive 250-step turns without mid-task amnesia)
      - 1.0 MB (1,024 KB) compact transcript.jsonl size (~50k-65k trajectory tokens)
    """
    rules = get_runtime_rules()
    max_turns = int(rules.get("compaction_max_turns", 10))
    max_steps = int(rules.get("compaction_max_steps", 200))
    max_mb = float(rules.get("compaction_max_mb", 0.35))
    max_age_seconds = 86400.0

    mult = float(high_water_multiplier) if high_water_multiplier is not None else 1.0
    if mult > 1.0:
        max_turns = max(max_turns + 1, int(math.ceil(max_turns * mult)))
        max_steps = int(math.ceil(max_steps * mult))
        max_mb = max_mb * mult
        max_age_seconds = 86400.0 * mult

    if current_turns >= max_turns:
        return True, f"turn count reached {current_turns}/{max_turns}"

    if not conv_id:
        return False, ""

    brain_dir = brain_root / conv_id / ".system_generated" / "logs"
    transcript_path = brain_dir / "transcript.jsonl"

    if transcript_path.exists():
        try:
            st = transcript_path.stat()
            size_mb = st.st_size / (1024 * 1024)
            if size_mb >= max_mb:
                return True, f"transcript size ({size_mb:.2f} MB) exceeds {max_mb:.1f} MB ceiling"

            from tools.bridge_stream import get_latest_transcript_step_index

            latest_idx = get_latest_transcript_step_index(conv_id, brain_base_dir=brain_root)
            if latest_idx >= 0:
                line_count = latest_idx + 1
            else:
                with open(transcript_path, "rb") as f:
                    line_count = sum(1 for _ in f)

            if line_count >= max_steps:
                return True, f"transcript steps ({line_count}) exceeds {max_steps}-step ceiling"

            if (time.time() - st.st_mtime) > max_age_seconds:
                if mult > 1.0:
                    return True, f"session age exceeds {max_age_seconds / 3600.0:g} hours"
                return True, "session age exceeds 24 hours"
        except Exception as e:
            print(f"[BridgeState] Error checking transcript compaction metrics: {e}")

    return False, ""


def _resolve_session_key(channel_id: int | str, mode: str, target_channel_id: int = TARGET_CHANNEL_ID) -> str:
    """Resolve the session storage key for a channel or thread, isolating Vulcan/Ivy from Zero's 'home' key."""
    cid = int(channel_id)
    if cid == FORGE_CHANNEL_ID:
        return str(FORGE_CHANNEL_ID)
    if cid == BASEBALL_CHANNEL_ID and is_ivy_agent():
        return str(BASEBALL_CHANNEL_ID)
    return get_home_session_key() if (mode == "home" and cid == target_channel_id) else str(channel_id)


def get_channel_session_id(channel_id: int | str, mode: str, target_channel_id: int = TARGET_CHANNEL_ID) -> str | None:
    """Look up active conversation ID bound to a channel or thread."""
    if SESSIONS_FILE.exists():
        try:
            with open(SESSIONS_FILE) as f:
                d = json.load(f)
                key = _resolve_session_key(channel_id, mode, target_channel_id)
                if int(channel_id) == FORGE_CHANNEL_ID and key not in d and is_vulcan_agent():
                    return d.get(get_home_session_key())
                if int(channel_id) == BASEBALL_CHANNEL_ID and key not in d and is_ivy_agent():
                    return d.get(get_home_session_key())
                return d.get(key)
        except Exception:
            return None
    return None


def set_channel_session_id(channel_id: int | str, mode: str, conv_id: str, target_channel_id: int = TARGET_CHANNEL_ID):
    """Atomically record conversation ID mapping for a channel or thread."""
    if _is_live_workspace_data_write_blocked(SESSIONS_FILE):
        return
    try:
        d = {}
        if SESSIONS_FILE.exists():
            try:
                with open(SESSIONS_FILE) as f:
                    d = json.load(f)
            except Exception:
                d = {}
        key = _resolve_session_key(channel_id, mode, target_channel_id)
        old_conv_id = d.get(key)
        if old_conv_id != conv_id:
            d[key] = conv_id
            tmp = SESSIONS_FILE.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(d, f, indent=2)
            tmp.replace(SESSIONS_FILE)
            print(f"[BridgeState] Persisted session mapping: {key} -> {conv_id}")
            meta_update = {"conv_id": conv_id, "last_active": int(time.time())}
            if old_conv_id:
                meta_update["parent_conv_id"] = old_conv_id
                meta = get_session_metadata(key)
                hist = list(meta.get("conv_history", []))
                if not hist or hist[-1] != old_conv_id:
                    hist.append(old_conv_id)
                meta_update["conv_history"] = hist[-10:]
            set_session_metadata(key, meta_update)
    except Exception as e:
        print(f"[BridgeState] Failed persisting session mapping: {e}")


def clear_channel_session_id(channel_id: int | str, mode: str, target_channel_id: int = TARGET_CHANNEL_ID):
    """Clear conversation ID mapping and reset session metadata."""
    if _is_live_workspace_data_write_blocked(SESSIONS_FILE):
        return
    try:
        key = _resolve_session_key(channel_id, mode, target_channel_id)
        keys_to_clear = [key]
        if (
            (int(channel_id) == FORGE_CHANNEL_ID and is_vulcan_agent())
            or (int(channel_id) == BASEBALL_CHANNEL_ID and is_ivy_agent())
        ):
            fallback_key = get_home_session_key()
            if fallback_key not in keys_to_clear:
                keys_to_clear.append(fallback_key)

        cleared_keys: list[str] = []
        removed_by_key: dict[str, str] = {}
        if SESSIONS_FILE.exists():
            with open(SESSIONS_FILE) as f:
                d = json.load(f)
            for k in keys_to_clear:
                if k in d:
                    cleared_keys.append(k)
                    if d[k]:
                        removed_by_key[k] = d[k]
                    del d[k]
            if cleared_keys:
                tmp = SESSIONS_FILE.with_suffix(".tmp")
                with open(tmp, "w") as f:
                    json.dump(d, f, indent=2)
                tmp.replace(SESSIONS_FILE)
                print(f"[BridgeState] Cleared session mapping for: {', '.join(cleared_keys)}")

        for k in keys_to_clear:
            reset_session_meta(k)
            old_conv_id = removed_by_key.get(k)
            if old_conv_id:
                meta = get_session_metadata(k)
                hist = list(meta.get("conv_history", []))
                if not hist or hist[-1] != old_conv_id:
                    hist.append(old_conv_id)
                set_session_metadata(k, {
                    "parent_conv_id": old_conv_id,
                    "conv_id": None,
                    "conv_history": hist[-10:]
                })
    except Exception as e:
        print(f"[BridgeState] Failed clearing session mapping: {e}")


def get_session_parent_id(sess_key: str) -> str | None:
    """Retrieve parent conversation ID for a session key if it was rotated."""
    meta = get_session_metadata(sess_key)
    return meta.get("parent_conv_id")


# Active model selection persistence
ACTIVE_MODEL = os.getenv("AGY_MODEL", "gemini-4-hydrogen-medium")
_CHANNEL_RUNTIME_MODELS: dict[str, str] = {}
if CONFIG_FILE.exists():
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
            if isinstance(cfg, dict):
                if cfg.get("model"):
                    ACTIVE_MODEL = cfg["model"]
                raw_channel_overrides = cfg.get("channel_model_overrides")
                if isinstance(raw_channel_overrides, dict):
                    for k, v in raw_channel_overrides.items():
                        if k is not None and v:
                            _CHANNEL_RUNTIME_MODELS[str(k).strip()] = str(v).strip()
    except Exception:
        pass


def get_active_model() -> str:
    global ACTIVE_MODEL
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
                if cfg.get("model"):
                    ACTIVE_MODEL = cfg["model"]
        except Exception:
            pass
    return ACTIVE_MODEL


def set_active_model(model_name: str) -> str:
    global ACTIVE_MODEL
    ACTIVE_MODEL = model_name
    save_runtime_config()
    return ACTIVE_MODEL


def get_channel_runtime_model(channel_id: int | str | None) -> str | None:
    """Return the persisted runtime model override for a specific channel, or None."""
    if channel_id is None or isinstance(channel_id, bool):
        return None
    cid_key = str(channel_id).strip()
    if not cid_key:
        return None
    if _is_live_workspace_data_write_blocked(CONFIG_FILE):
        val = _CHANNEL_RUNTIME_MODELS.get(cid_key)
        return str(val).strip() if val else None
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                raw_overrides = cfg.get("channel_model_overrides")
                _CHANNEL_RUNTIME_MODELS.clear()
                if isinstance(raw_overrides, dict):
                    for k, v in raw_overrides.items():
                        if k is not None and v:
                            _CHANNEL_RUNTIME_MODELS[str(k).strip()] = str(v).strip()
        except Exception:
            pass
    val = _CHANNEL_RUNTIME_MODELS.get(cid_key)
    return str(val).strip() if val else None


def set_channel_runtime_model(channel_id: int | str | None, model_name: str | None) -> str | None:
    """Persist or clear a per-channel runtime model override in runtime_config.json."""
    if channel_id is None or isinstance(channel_id, bool):
        return None
    cid_key = str(channel_id).strip()
    if not cid_key:
        return None
    normalized_model = str(model_name).strip() if model_name else None
    if not _is_live_workspace_data_write_blocked(CONFIG_FILE) and CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
            if isinstance(cfg, dict) and isinstance(cfg.get("channel_model_overrides"), dict):
                _CHANNEL_RUNTIME_MODELS.clear()
                for k, v in cfg["channel_model_overrides"].items():
                    if k is not None and v:
                        _CHANNEL_RUNTIME_MODELS[str(k).strip()] = str(v).strip()
        except Exception:
            pass
    if normalized_model:
        _CHANNEL_RUNTIME_MODELS[cid_key] = normalized_model
    else:
        _CHANNEL_RUNTIME_MODELS.pop(cid_key, None)
    save_runtime_config(channel_overrides_authoritative=True)
    return normalized_model


def save_runtime_config(channel_overrides_authoritative: bool = False):
    """Save runtime settings (like active model and channel overrides) to persistent storage."""
    if _is_live_workspace_data_write_blocked(CONFIG_FILE):
        return
    try:
        cfg = {}
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE) as f:
                    cfg = json.load(f)
                if not isinstance(cfg, dict):
                    cfg = {}
            except Exception:
                cfg = {}
        cfg["model"] = ACTIVE_MODEL
        if channel_overrides_authoritative:
            overrides = {
                str(k).strip(): str(v).strip()
                for k, v in _CHANNEL_RUNTIME_MODELS.items()
                if k is not None and v
            }
        else:
            overrides = {}
            raw_existing = cfg.get("channel_model_overrides")
            if isinstance(raw_existing, dict):
                for k, v in raw_existing.items():
                    if k is not None and v:
                        overrides[str(k).strip()] = str(v).strip()
            for k, v in _CHANNEL_RUNTIME_MODELS.items():
                if k is not None and v:
                    overrides[str(k).strip()] = str(v).strip()
        if overrides:
            cfg["channel_model_overrides"] = overrides
        else:
            cfg.pop("channel_model_overrides", None)
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=2)
        if not _is_test_runtime():
            for spath, nested in [("/root/.gemini/antigravity-cli/settings.json", False), ("/root/.gemini/config/config.json", True)]:
                try:
                    with open(spath) as sf:
                        sdata = json.load(sf)
                    if nested:
                        sdata.setdefault("userSettings", {})["model"] = ACTIVE_MODEL
                    else:
                        sdata["model"] = ACTIVE_MODEL
                    with open(spath, "w") as sf:
                        json.dump(sdata, sf, indent=2)
                except Exception:
                    pass
    except Exception as e:
        print(f"[BridgeState] Failed saving runtime config: {e}")


class PersistentTurnQueue:
    """Atomic JSON-backed async turn queue that survives restarts."""
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.queue = asyncio.Queue()
        self.pending_items = []

    def load_persisted(self):
        items = []
        if self.filepath.exists():
            try:
                with open(self.filepath) as f:
                    items = json.load(f)
            except Exception:
                items = []
        self.pending_items = []
        self._persist()
        return items

    def _persist(self):
        if _is_live_workspace_data_write_blocked(self.filepath):
            return
        try:
            serializable = []
            for it in self.pending_items:
                if isinstance(it, dict) and "prompt" in it:
                    q_epoch = it.get("queued_at_epoch")
                    if not isinstance(q_epoch, (int, float)) or q_epoch <= 0:
                        q_epoch = time.time()
                    serializable.append({
                        "prompt": it["prompt"],
                        "attachments": it.get("attachments", []),
                        "queued_at_epoch": q_epoch,
                        "channel_id": it.get("channel_id"),
                        "mode": it.get("mode"),
                        "author_name": it.get("author_name", ""),
                        "is_thread_task": bool(it.get("is_thread_task", False)),
                        "from_choice_button": bool(it.get("from_choice_button", False)),
                    })
            tmp = self.filepath.with_suffix(".tmp")
            with open(tmp, "w") as f:
                json.dump(serializable, f, indent=2)
            tmp.replace(self.filepath)
        except Exception as e:
            print(f"[TurnQueue] Persist error: {e}")

    async def put(self, item: dict):
        if isinstance(item, dict):
            item.setdefault("queued_at", time.perf_counter())
            item.setdefault("queued_at_epoch", time.time())
            if item.get("from_choice_button") and item.get("mode", "home") != "external":
                mark_pending_choice_button_turn(
                    item.get("channel_id", TARGET_CHANNEL_ID),
                    item.get("prompt", ""),
                )
        self.pending_items.append(item)
        self._persist()
        await self.queue.put(item)

    async def get(self):
        return await self.queue.get()

    def task_done(self, item=None):
        if item is not None:
            if item in self.pending_items:
                try:
                    self.pending_items.remove(item)
                except ValueError:
                    pass
            else:
                prompt = item.get("prompt") if isinstance(item, dict) else None
                if prompt:
                    self.pending_items = [p for p in self.pending_items if p.get("prompt") != prompt]
            self._persist()
        else:
            if self.pending_items:
                self.pending_items.pop(0)
                self._persist()
        self.queue.task_done()

    def empty(self):
        return self.queue.empty() and len(self.pending_items) == 0


def update_beacon(state: str = "IDLE", prompt: str = "", channel_id: int | str = None):
    """Update liveness beacon timestamp and state for watchdog monitoring."""
    if _is_live_workspace_data_write_blocked(BEACON_FILE):
        return
    try:
        clean_prompt = prompt or ""
        if "[CURRENT USER PROMPT]:" in clean_prompt:
            clean_prompt = clean_prompt.split("[CURRENT USER PROMPT]:", 1)[1].strip()
        elif "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:" in clean_prompt:
            clean_prompt = re.sub(r"\[PREVIOUS SESSION CARRY-FORWARD CONTEXT\]:.*?(?=\n\n|\Z)", "", clean_prompt, flags=re.DOTALL).strip()
        # Strip Discord mentions (<@123>, <#456>, <@&789>) and XML/HTML tags while preserving math inequalities and generics
        clean_prompt = re.sub(r"<[@#][!&]?[0-9]+>", "", clean_prompt)
        clean_prompt = re.sub(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|TASK_OUTPUT|[a-zA-Z]{2,})(?:\s+[^>]*)?/?>", "", clean_prompt).strip()
        clean_prompt = re.sub(r"\[System Time & Timezone\]:[^\n]*(?:\n\s*[•\-\*][^\n]*)*\n*", "", clean_prompt).strip()
        clean_prompt = re.sub(r"\[GIF Cadence Tracker[^\n]*(?:\n\s*[•\-\*][^\n]*)*\n*", "", clean_prompt).strip()
        clean_prompt = clean_prompt.strip()

        data = {}
        if BEACON_FILE.exists():
            try:
                with open(BEACON_FILE) as f:
                    data = json.load(f)
            except Exception:
                data = {}

        data.update({
            "state": state,
            "ts": time.time(),
            "time_pt": datetime.now(PT_TZ).strftime("%Y-%m-%d %I:%M:%S %p PT"),
            "prompt": clean_prompt[:120] if clean_prompt else "",
            "channel_id": int(channel_id) if str(channel_id).isdigit() else channel_id
        })
        tmp = BEACON_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
        tmp.replace(BEACON_FILE)
    except Exception:
        pass


def update_gateway_heartbeat(bot=None, status: str = "connected") -> dict:
    """Update dynamic Discord gateway heartbeat and latency in liveness_beacon.json."""
    if _is_live_workspace_data_write_blocked(BEACON_FILE):
        return {}
    data = {}
    try:
        if BEACON_FILE.exists():
            try:
                with open(BEACON_FILE) as f:
                    data = json.load(f)
            except Exception:
                data = {}

        now = time.time()
        latency = None
        if bot and hasattr(bot, "latency"):
            try:
                latency = round(bot.latency * 1000, 1)
            except Exception:
                pass

        data["gateway_heartbeat"] = now
        data["gateway_status"] = status
        data["gateway_latency_ms"] = latency
        data["gateway_time_pt"] = datetime.now(PT_TZ).strftime("%Y-%m-%d %I:%M:%S %p PT")
        if "state" not in data:
            data["state"] = "IDLE"
            data["ts"] = now

        tmp = BEACON_FILE.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
        tmp.replace(BEACON_FILE)
    except Exception:
        pass
    return data


def is_container_restart_intent(text: str) -> bool:
    """Detect explicit commands or natural language requests to restart the Docker container via SSH."""
    clean = text.strip().strip("'\"`“”‘’").strip().lower()
    if not clean:
        return False

    if clean in (
        "restart docker container", "restart container", "restart container now",
        "reboot docker container", "reboot container", "docker restart",
        "restart the docker container", "restart the container",
        "reboot the container", "reboot the docker container"
    ):
        return True

    pattern = r"^(hey\s+zero[,:\s]*)?(please\s+)?(can\s+you\s+)?(do\s+(a\s+)?)?(restart|reboot)\s+(the\s+)?(docker\s+container|container)(\s+now)?[.!?]*$"
    if re.match(pattern, clean, re.IGNORECASE):
        return True

    return False


def is_reload_intent(text: str) -> bool:
    """Detect explicit commands or natural language requests to restart/reload the bot/bridge in-place."""
    clean = text.strip().strip("'\"`“”‘’").strip().lower()
    if not clean:
        return False

    # Container restarts take precedence and are distinct
    if is_container_restart_intent(text):
        return False

    # Exact slash/bang commands
    if clean in ("!reload", "/reload", "!restart", "/restart", "!reboot", "/reboot"):
        return True

    # Single-word requests
    if clean in ("reload", "restart", "reboot"):
        return True

    # Common natural language phrases
    pattern = r"^(hey\s+zero[,:\s]*)?(please\s+)?(can\s+you\s+)?(do\s+(a\s+)?)?(restart|reload|reboot)(\s+(yourself|the\s+bridge|bridge|now|zero))?(\s+(now|in-place|in\s+place))?[.!?]*$"
    if re.match(pattern, clean, re.IGNORECASE):
        return True

    # Common conversational phrases
    if clean in (
        "yes restart", "yes reload", "yes reboot",
        "restart please", "reload please",
        "restart bridge now",
        "reload bridge now", "restart now", "reload now",
        "reboot now", "reload the bridge",
        "restart the bridge", "restart yourself please",
        "reboot yourself",
        "reload bridge in-place", "reload bridge in place",
        "restart bridge in-place", "restart bridge in place",
        "reload in-place", "reload in place"
    ):
        return True

    return False


def sync_credentials() -> bool:
    """Validate, sanitize, repair, and atomically mirror the Antigravity OAuth token.

    Prevents 'invalid character after top-level value' outages by:
    1. Detecting and stripping trailing bytes (e.g. non-truncated background daemon writes).
    2. Restoring from valid persistent backups if primary token is missing, empty, or corrupted.
    3. Writing atomically via temporary files and os.replace() with fsync to prevent partial reads.
    4. Mirroring clean, validated tokens to all persistent backup locations.
    """
    src = "/root/.gemini/antigravity-cli/antigravity-oauth-token"
    dsts = [
        "/root/.gemini/antigravity-oauth-token.bak",
        "/root/.config/antigravity/antigravity-oauth-token",
        "/root/.config/antigravity/antigravity-oauth-token.bak",
    ]

    def _is_valid_token(d: dict) -> bool:
        if not isinstance(d, dict):
            return False
        return "token" in d or "access_token" in d or "auth_method" in d

    def _atomic_write(path: str, content: str, mode: int = 0o600):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    parsed_data = None
    needs_repair = False

    # 1. Inspect primary source
    if os.path.exists(src):
        try:
            with open(src, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if raw:
                try:
                    data = json.loads(raw)
                    if _is_valid_token(data):
                        parsed_data = data
                except json.JSONDecodeError:
                    # Trailing or leading garbage detected (e.g. non-truncated rewrite)
                    decoder = json.JSONDecoder()
                    start_brace = raw.find("{")
                    if start_brace != -1:
                        try:
                            data, end_idx = decoder.raw_decode(raw[start_brace:])
                            if _is_valid_token(data):
                                parsed_data = data
                                needs_repair = True
                                print(
                                    f"[BridgeState] Sanitized token with trailing garbage ({len(raw)} -> {end_idx} chars)"
                                )
                        except Exception as de:
                            print(f"[BridgeState] Failed to decode raw JSON token: {de}")
        except Exception as e:
            print(f"[BridgeState] Error reading token at {src}: {e}")

    # 2. If primary invalid or missing, recover from backups
    if not parsed_data:
        for b_path in dsts:
            if os.path.exists(b_path):
                try:
                    with open(b_path, "r", encoding="utf-8") as f:
                        b_raw = f.read().strip()
                    b_data = json.loads(b_raw)
                    if _is_valid_token(b_data):
                        parsed_data = b_data
                        needs_repair = True
                        print(f"[BridgeState] Recovered valid OAuth token from backup: {b_path}")
                        break
                except Exception:
                    continue

    if not parsed_data:
        print("[BridgeState] Warning: No valid OAuth token found in primary or backup locations.")
        return False

    clean_json_str = json.dumps(parsed_data, indent=2)

    # 3. Atomically repair primary if needed
    if needs_repair or not os.path.exists(src):
        try:
            _atomic_write(src, clean_json_str)
            print(f"[BridgeState] Atomically wrote sanitized token to {src}")
        except Exception as e:
            print(f"[BridgeState] Error writing sanitized token to {src}: {e}")
            return False

    # 4. Atomically mirror to backups (skipping writes if identical)
    for b_path in dsts:
        try:
            if os.path.exists(b_path):
                try:
                    with open(b_path, "r", encoding="utf-8") as f:
                        if f.read().strip() == clean_json_str.strip():
                            continue
                except Exception:
                    pass
            _atomic_write(b_path, clean_json_str)
        except Exception as e:
            print(f"[BridgeState] Failed to mirror token to {b_path}: {e}")

    return True
