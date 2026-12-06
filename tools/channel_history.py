#!/usr/bin/env python3
# ruff: noqa
"""
channel_history.py - Multi-Agent Channel Message Buffer & Context Builder
Maintains a rolling sliding window of channel messages for multi-agent awareness,
enables passive observation without unsolicited interruption, and formats
recent channel history for LLM turns.
"""

import argparse
import json
import os
import sys
import tempfile
import time
import re
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from collections import deque

PT_TZ = ZoneInfo("America/Los_Angeles")

_FALLBACK_CRAB_CAVERN_CHANNEL_IDS = frozenset({
    1534436119888793750,  # #the-banana-stand
    1534452820995080192,  # #lounge
    1551465050072416286,  # #side-project
    1552732003076669460,  # #mirrormere
    1558202642663211169,  # #agora
    1561509863018856468,  # #gotchi
    1562544598423965856,  # #r-residentagents
})


def _get_crab_cavern_channel_id_strs() -> set[str]:
    """Return normalized string IDs for Crab Cavern channels from bridge_state (with fallback)."""
    try:
        from tools.bridge_state import CRAB_CAVERN_CHANNEL_IDS
        return {str(cid).strip() for cid in CRAB_CAVERN_CHANNEL_IDS}
    except Exception:
        try:
            repo_root = str(Path(__file__).resolve().parent.parent)
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
            from tools.bridge_state import CRAB_CAVERN_CHANNEL_IDS
            return {str(cid).strip() for cid in CRAB_CAVERN_CHANNEL_IDS}
        except Exception:
            return {str(cid) for cid in _FALLBACK_CRAB_CAVERN_CHANNEL_IDS}

DATA_DIR = Path("/workspace/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
CHANNEL_HISTORY_FILE = DATA_DIR / "channel_history.json"
CHANNEL_WATERMARKS_FILE = DATA_DIR / "channel_seen_watermarks.json"
MAX_HISTORY_PER_CHANNEL = 40

# Linked channel groups for cross-room awareness (e.g., Crab Cavern)
LINKED_CHANNEL_GROUPS = [
    {
        "1534452820995080192": "lounge",
        "1534436119888793750": "the-banana-stand",
    }
]

# In-memory deque store: channel_id (str) -> deque of message dicts
_history_store: dict[str, deque] = {}
_seen_watermarks: dict[str, int] = {}
_last_save_time = 0.0
_history_loaded = False

def _atomic_write_json(target_path: Path, data: object, prefix: str) -> None:
    """Atomically write JSON data to target_path via a unique temp file and fsync."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def load_history() -> dict[str, deque]:
    """Load persistent history from disk into memory."""
    global _history_store, _history_loaded
    _history_loaded = True
    if CHANNEL_HISTORY_FILE.exists():
        try:
            with open(CHANNEL_HISTORY_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                for ch_id, msgs in raw.items():
                    _history_store[str(ch_id)] = deque(msgs[-MAX_HISTORY_PER_CHANNEL:], maxlen=MAX_HISTORY_PER_CHANNEL)
        except Exception as e:
            print(f"[ChannelHistory] Warning: Could not load history from {CHANNEL_HISTORY_FILE}: {e}", file=sys.stderr)
    return _history_store

def save_history(force: bool = False):
    """Persist history to disk, debounced to at most once every 5 seconds unless forced."""
    global _last_save_time
    now = time.time()
    if not force and (now - _last_save_time) < 5.0:
        return
    try:
        serializable = {ch_id: list(q) for ch_id, q in list(_history_store.items())}
        _atomic_write_json(CHANNEL_HISTORY_FILE, serializable, prefix=".channel_history_")
        _last_save_time = now
    except Exception as e:
        print(f"[ChannelHistory] Warning: Could not save history to {CHANNEL_HISTORY_FILE}: {e}", file=sys.stderr)

def record_message(
    channel_id: int | str,
    channel_name: str,
    author_name: str,
    is_bot: bool,
    content: str,
    msg_id: int | None = None,
    reply_to_id: int | None = None,
    timestamp: str | None = None,
    reply_to_author: str | None = None,
    reply_to_snippet: str | None = None,
    embed_summary: str | None = None,
) -> dict | None:
    """Record an incoming or outgoing message into the channel history buffer."""
    ch_key = str(channel_id)
    if not _history_loaded and not _history_store:
        load_history()
    if ch_key not in _history_store:
        _history_store[ch_key] = deque(maxlen=MAX_HISTORY_PER_CHANNEL)

    effective_content = (content or "").strip() or (embed_summary or "").strip()
    if not effective_content:
        return None

    # Avoid duplicate message IDs if already recorded, or backfill id if previously recorded without id
    if msg_id is not None:
        for existing in reversed(_history_store[ch_key]):
            if existing.get("id") == msg_id:
                if not (existing.get("content") or "").strip() and effective_content:
                    existing["content"] = effective_content
                    save_history()
                return existing
            if existing.get("id") is None and existing.get("author") == author_name and existing.get("content") in (content, effective_content):
                existing["id"] = msg_id
                save_history()
                return existing

    if not timestamp:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    if reply_to_id and not reply_to_author:
        for q in _history_store.values():
            for m in q:
                if m.get("id") == reply_to_id:
                    reply_to_author = m.get("author")
                    reply_to_snippet = m.get("content", "")
                    break
            if reply_to_author:
                break

    entry = {
        "id": msg_id,
        "channel_id": str(channel_id),
        "channel_name": channel_name,
        "author": author_name,
        "is_bot": is_bot,
        "content": effective_content,
        "reply_to": reply_to_id,
        "reply_to_author": reply_to_author,
        "reply_to_snippet": reply_to_snippet,
        "timestamp": timestamp,
        "reactions": {},
    }

    _history_store[ch_key].append(entry)
    save_history()
    return entry


def record_reaction(
    channel_id: int | str,
    msg_id: int,
    emoji: str,
    user_name: str,
    added: bool = True,
) -> bool:
    """Attach or remove an emoji reaction on an existing buffered message in channel history."""
    if not emoji or not user_name or msg_id is None:
        return False
    ch_key = str(channel_id)
    if ch_key not in _history_store and not _history_store:
        load_history()

    queues_to_scan = []
    if ch_key in _history_store:
        queues_to_scan.append(_history_store[ch_key])
    for k, q in _history_store.items():
        if k != ch_key:
            queues_to_scan.append(q)

    for q in queues_to_scan:
        for m in reversed(q):
            if m.get("id") == msg_id:
                reacts = m.setdefault("reactions", {})
                if not isinstance(reacts, dict):
                    reacts = {}
                    m["reactions"] = reacts
                users = reacts.setdefault(emoji, [])
                if not isinstance(users, list):
                    users = []
                    reacts[emoji] = users
                if added:
                    # If warming from history with 'xN' count, only set if no named users exist yet
                    if user_name.startswith("x") and user_name[1:].isdigit():
                        if not users:
                            users.append(user_name)
                            save_history()
                            return True
                        return False
                    # Remove placeholder 'xN' count once named user reaction events arrive
                    users[:] = [u for u in users if not (isinstance(u, str) and u.startswith("x") and u[1:].isdigit())]
                    if user_name not in users:
                        users.append(user_name)
                        save_history()
                        return True
                else:
                    if user_name in users:
                        users.remove(user_name)
                        if not users:
                            reacts.pop(emoji, None)
                        save_history()
                        return True
                return False
    return False

def get_recent_messages(channel_id: int | str, limit: int = 15, exclude_msg_id: int | None = None) -> list[dict]:
    """Retrieve recent messages for a channel up to limit, oldest to newest."""
    if limit <= 0:
        return []
    ch_key = str(channel_id)
    if ch_key not in _history_store and not _history_store:
        load_history()

    msgs = list(_history_store.get(ch_key, []))
    if exclude_msg_id is not None:
        msgs = [m for m in msgs if m.get("id") != exclude_msg_id]
    return msgs[-limit:]

def format_ts_pt(raw_ts: str | None) -> str:
    """Convert raw 'YYYY-MM-DD HH:MM:SS UTC' timestamp to clean 'hh:mm:ss AM/PM PT'."""
    if not raw_ts or not isinstance(raw_ts, str):
        return ""
    try:
        if "UTC" in raw_ts:
            dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
            return dt.astimezone(PT_TZ).strftime("%I:%M:%S %p PT")
    except Exception:
        pass
    return raw_ts.split(" ")[1] if " " in raw_ts else raw_ts

_AUTHOR_DISPLAY_MAP = {
    "arcane": "Alex (Arcane)",
    "azylman": "Alex (Arcane)",
    "arbiter": "Mike (Arbiter)",
    "moon problem": "Dr. Coley",
    "ian": "Dr. Coley",
    "ian coley": "Dr. Coley",
    "wotnarg": "David (wotnarg)",
}


def _normalize_author_name(name: str | None) -> str:
    """Map known Discord handles/nicknames to canonical human names."""
    if not name:
        return "Unknown"
    cleaned = str(name).strip()
    return _AUTHOR_DISPLAY_MAP.get(cleaned.lower(), cleaned)


def _format_message_line(m: dict, context_msgs: list[dict] | None = None) -> str:
    """Format single message line with timestamp, author, reply context, and truncated content."""
    ts = format_ts_pt(m.get("timestamp", ""))
    author_name = _normalize_author_name(m.get("author"))
    author_label = f"{author_name}" + (" (bot)" if m.get("is_bot") else "")
    content = m.get("content", "").strip()
    if len(content) > 600:
        content = content[:590] + "... [truncated]"

    reply_annot = ""
    reply_id = m.get("reply_to")
    if reply_id:
        target_author = m.get("reply_to_author")
        target_snip = m.get("reply_to_snippet")
        if not target_author and context_msgs:
            for cand in context_msgs:
                if cand.get("id") == reply_id:
                    target_author = cand.get("author")
                    target_snip = cand.get("content")
                    break
        if not target_author and _history_store:
            for q in _history_store.values():
                for cand in q:
                    if cand.get("id") == reply_id:
                        target_author = cand.get("author")
                        target_snip = cand.get("content")
                        break
                if target_author:
                    break

        if target_author:
            norm_target = _normalize_author_name(target_author)
            clean_snip = (target_snip or "").strip().replace("\n", " ")
            if len(clean_snip) > 40:
                clean_snip = clean_snip[:37] + "..."
            if clean_snip:
                reply_annot = f" (replying to @{norm_target}: \"{clean_snip}\")"
            else:
                reply_annot = f" (replying to @{norm_target})"
        else:
            reply_annot = " (replying to previous message)"

    react_annot = ""
    reacts = m.get("reactions")
    if isinstance(reacts, dict) and reacts:
        r_parts = []
        for em, u_list in reacts.items():
            if isinstance(u_list, list) and u_list:
                r_parts.append(f"{em} ({', '.join(_normalize_author_name(str(u)) for u in u_list)})")
            elif isinstance(u_list, int) and u_list > 0:
                r_parts.append(f"{em} (x{u_list})")
        if r_parts:
            react_annot = f" [Reacts: {', '.join(r_parts)}]"

    return f"[{ts}] {author_label}{reply_annot}: {content}{react_annot}"

def format_channel_context(
    channel_id: int | str,
    limit: int = 15,
    exclude_msg_id: int | None = None,
    max_chars: int = 4000,
    include_linked_channels: bool = True,
    peer_limit: int = 10,
    max_peer_age_seconds: int = 3600,
    parent_channel_id: int | str | None = None
) -> str:
    """Format recent channel history into a clean, chronological context block for LLM turns,
    including linked peer channels (e.g. #lounge <-> #the-banana-stand) when configured."""
    recent = get_recent_messages(channel_id, limit=limit, exclude_msg_id=exclude_msg_id)
    active_block = ""
    if recent:
        lines = []
        total_len = 0
        # Walk newest to oldest to enforce max_chars budget, then reverse
        for m in reversed(recent):
            line = _format_message_line(m, context_msgs=recent)
            if total_len + len(line) > max_chars:
                break
            lines.append(line)
            total_len += len(line)

        lines.reverse()
        ch_name = recent[-1].get("channel_name", "")
        header = f"--- RECENT CHANNEL HISTORY (#{ch_name or channel_id}, last {len(lines)} messages, PT timezone) ---"
        footer = "--- END RECENT CHANNEL HISTORY ---"
        active_block = f"{header}\n" + "\n".join(lines) + f"\n{footer}"

    peer_blocks = []
    if include_linked_channels:
        ch_key = str(channel_id)
        p_key = str(parent_channel_id) if parent_channel_id else None
        now_ts = datetime.now(timezone.utc)
        for group in LINKED_CHANNEL_GROUPS:
            if ch_key in group or (p_key and p_key in group):
                for peer_id, peer_name in group.items():
                    if peer_id == ch_key or (p_key and peer_id == p_key):
                        continue
                    peer_msgs = get_recent_messages(peer_id, limit=peer_limit)
                    if not peer_msgs:
                        continue

                    valid_peer_msgs = []
                    for pm in peer_msgs:
                        raw_ts = pm.get("timestamp")
                        if raw_ts and max_peer_age_seconds > 0:
                            try:
                                msg_dt = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
                                if (now_ts - msg_dt).total_seconds() > max_peer_age_seconds:
                                    continue
                            except Exception:
                                pass
                        valid_peer_msgs.append(pm)

                    if not valid_peer_msgs:
                        continue

                    p_lines = []
                    p_len = 0
                    for pm in reversed(valid_peer_msgs):
                        line = _format_message_line(pm, context_msgs=valid_peer_msgs)
                        if p_len + len(line) > 2500:
                            break
                        p_lines.append(line)
                        p_len += len(line)

                    p_lines.reverse()
                    p_header = f"--- CROSS-CHANNEL AWARENESS (#{peer_name or peer_id}, last {len(p_lines)} messages, PT timezone) ---"
                    p_footer = f"--- END CROSS-CHANNEL AWARENESS (#{peer_name or peer_id}) ---"
                    peer_blocks.append(f"{p_header}\n" + "\n".join(p_lines) + f"\n{p_footer}")

    blocks = [b for b in [active_block] + peer_blocks if b]
    return "\n\n".join(blocks)

def is_handoff_addressed_to_zero(content: str) -> bool:
    """
    Check if a message contains a v0 handoff block explicitly targeting Zero
    or requiring response from Zero. Physical snowflake tags override envelope defaults.
    """
    try:
        # Physical mention invariant: explicit tag/mention wakes Zero regardless of envelope to/reply
        if (
            "<@1542285964213358633>" in content
            or "<@!1542285964213358633>" in content
            or re.search(r"@zero\b", content, re.IGNORECASE)
            or re.search(r"@robot\b", content, re.IGNORECASE)
            or "<@&1542294519914037341>" in content
            or "<@&1543285916506783799>" in content
        ):
            return True

        if "🍌 **Discussion Concluded**" in content and ("<@1542285964213358633>" in content or "@zero" in content.lower()):
            return True

        from tools.handoff import parse_envelope
        env = parse_envelope(content)
        if not env:
            return False

        # Target or to specified
        target = str(env.get("to") or env.get("target") or env.get("recipient") or "").lower()
        if "zero" in target:
            return True

        # Subject or evidence referencing Zero
        subj = str(env.get("subject") or "").lower()
        if "zero" in subj and env.get("reply") != "none":
            return True

        # If reply is required and no specific other target is named
        if env.get("reply") == "required" and not target:
            return True

    except Exception:
        pass
    return False

def load_watermarks() -> dict[str, int]:
    """Load persistent per-channel seen message ID watermarks from disk."""
    global _seen_watermarks
    if CHANNEL_WATERMARKS_FILE.exists():
        try:
            with open(CHANNEL_WATERMARKS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, dict):
                    loaded: dict[str, int] = {}
                    for ch_id, msg_id in raw.items():
                        if msg_id is not None and not isinstance(msg_id, bool):
                            try:
                                loaded[str(ch_id)] = int(msg_id)
                            except (TypeError, ValueError):
                                pass
                    _seen_watermarks = loaded
        except Exception as e:
            print(f"[ChannelHistory] Warning: Could not load watermarks from {CHANNEL_WATERMARKS_FILE}: {e}", file=sys.stderr)
    return _seen_watermarks


def save_watermarks() -> None:
    """Persist per-channel seen watermarks atomically to disk."""
    try:
        _atomic_write_json(CHANNEL_WATERMARKS_FILE, dict(_seen_watermarks), prefix=".channel_watermarks_")
    except Exception as e:
        print(f"[ChannelHistory] Warning: Could not save watermarks to {CHANNEL_WATERMARKS_FILE}: {e}", file=sys.stderr)


def get_channel_watermark(channel_id: int | str) -> int | None:
    """Return the persisted last seen message ID watermark for a channel, if any."""
    return _seen_watermarks.get(str(channel_id))


def _coerce_int_id(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str) and val.isdigit():
        return int(val)
    return None


def mark_channel_seen(channel_id: int | str, msg_id: int | None = None) -> int | None:
    """Advance the per-channel seen watermark to msg_id (or the latest recorded message ID)."""
    ch_key = str(channel_id)
    target_id = _coerce_int_id(msg_id)
    if target_id is None:
        if ch_key not in _history_store and not _history_store:
            load_history()
        msgs = list(_history_store.get(ch_key, []))
        candidate_ids = [cid for m in msgs if (cid := _coerce_int_id(m.get("id"))) is not None]
        if not candidate_ids:
            return _seen_watermarks.get(ch_key)
        target_id = max(candidate_ids)

    prev = _seen_watermarks.get(ch_key)
    if prev is None or target_id > prev:
        _seen_watermarks[ch_key] = target_id
        save_watermarks()
    return _seen_watermarks.get(ch_key)


def format_unseen_delta_context(
    channel_id: int | str,
    exclude_msg_id: int | None = None,
    max_chars: int = 4000,
) -> str:
    """Format only messages posted in channel_id AFTER the last seen watermark.

    On first boot (no watermark recorded yet for channel_id), safely initializes the
    watermark without dumping pre-existing history and returns "".
    """
    ch_key = str(channel_id)
    if ch_key not in _history_store and not _history_store:
        load_history()

    msgs = list(_history_store.get(ch_key, []))
    excl_id = _coerce_int_id(exclude_msg_id)
    wm = _seen_watermarks.get(ch_key)

    if wm is None:
        # First boot / uninitialized channel: anchor watermark to current history without dumping old backlog
        candidate_ids = [
            cid
            for m in msgs
            if (cid := _coerce_int_id(m.get("id"))) is not None and (excl_id is None or cid != excl_id)
        ]
        init_id = max(candidate_ids) if candidate_ids else excl_id
        if init_id is not None:
            mark_channel_seen(ch_key, msg_id=init_id)
        return ""

    # Locate watermark position in deque to support None or non-monotonic IDs after watermark
    wm_idx = None
    for idx, m in enumerate(msgs):
        if _coerce_int_id(m.get("id")) == wm:
            wm_idx = idx

    if wm_idx is not None:
        after_wm = msgs[wm_idx + 1:]
    else:
        after_wm = [
            m for m in msgs
            if (cid := _coerce_int_id(m.get("id"))) is not None and cid > wm
        ]

    if excl_id is not None:
        unseen = [m for m in after_wm if _coerce_int_id(m.get("id")) != excl_id]
    else:
        unseen = after_wm

    if not unseen:
        return ""

    ch_name = unseen[-1].get("channel_name") or (msgs[-1].get("channel_name", "") if msgs else "")
    ch_label = ch_name or ch_key
    footer = "--- END UNSEEN CHANNEL MESSAGES ---"
    sample_header = f"--- UNSEEN CHANNEL MESSAGES SINCE LAST TURN (#{ch_label}, {len(unseen)} messages, PT timezone) ---"
    wrapper_overhead = len(sample_header) + len(footer) + 2
    line_budget = max_chars - wrapper_overhead if max_chars > wrapper_overhead + 40 else max_chars

    lines = []
    total_len = 0
    # Walk newest to oldest to enforce max_chars budget, then reverse
    for m in reversed(unseen):
        line = _format_message_line(m, context_msgs=msgs)
        sep_len = 1 if lines else 0
        if total_len + sep_len + len(line) > line_budget:
            if not lines and line_budget > 20:
                lines.append(line[: line_budget - 15] + "... [truncated]")
            break
        lines.append(line)
        total_len += sep_len + len(line)

    if not lines:
        return ""

    lines.reverse()
    header = f"--- UNSEEN CHANNEL MESSAGES SINCE LAST TURN (#{ch_label}, {len(lines)} messages, PT timezone) ---"
    return f"{header}\n" + "\n".join(lines) + f"\n{footer}"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for scoped read-only channel history inspection with Crab Cavern air-gap enforcement."""
    parser = argparse.ArgumentParser(description="Read recent Discord channel history in Pacific Time (PT)")
    parser.add_argument("--channel", required=True, type=str, help="Discord channel ID to inspect")
    parser.add_argument("--limit", type=int, default=20, help="Number of recent messages to return (1..100, default: 20)")
    parser.add_argument("--json", action="store_true", help="Output raw JSON payload with PT-formatted timestamps")
    args = parser.parse_args(argv)

    target_ch = str(args.channel).strip()
    if not target_ch:
        sys.stderr.write("Error: --channel must be a non-empty channel ID.\n")
        return 2

    caller_ch = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    crab_ids = _get_crab_cavern_channel_id_strs()
    if caller_ch and caller_ch in crab_ids and target_ch not in crab_ids:
        sys.stderr.write(
            f"Crab Cavern Air-Gap Error: --channel {target_ch} is not a shared Crab Cavern channel "
            f"(caller DISCORD_CHANNEL_ID={caller_ch}). Access to non-Crab-Cavern channels is blocked.\n"
        )
        return 2

    limit = max(1, min(int(args.limit), 100))
    msgs = get_recent_messages(target_ch, limit=limit)

    if args.json:
        payload = {
            "channel_id": target_ch,
            "channel_name": msgs[-1].get("channel_name", "") if msgs else "",
            "limit": limit,
            "count": len(msgs),
            "messages": [
                {
                    **m,
                    "timestamp_pt": format_ts_pt(m.get("timestamp")),
                }
                for m in msgs
            ],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if not msgs:
        print(f"No recorded messages for channel {target_ch}.")
        return 0

    ch_name = msgs[-1].get("channel_name") or target_ch
    print(f"--- CHANNEL HISTORY (#{ch_name}, {len(msgs)} messages, PT timezone) ---")
    for m in msgs:
        print(_format_message_line(m, context_msgs=msgs))
    print("--- END CHANNEL HISTORY ---")
    return 0


# Initialize on module import
load_history()
load_watermarks()

if __name__ == "__main__":
    sys.exit(main())
