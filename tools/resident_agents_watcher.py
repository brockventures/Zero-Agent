#!/usr/bin/env python3
# ruff: noqa: BLE001, EXE001, I001, PIE810, RUF046, RUF059, RUF100, S110, SIM102, SIM103, SIM117, TRY004, UP006, UP017, UP035, UP045
"""ResidentAgents Subreddit Watcher, Auto-Approver & Daily Megathread Rotation Sidecar.

Polls r/ResidentAgents (new.json, comments.json, about/modqueue.json, about/spam.json)
via the authenticated Pixel 8 Pro browser session over CDP:
1. Auto-approves posts and comments from legitimate (non-shadowbanned) accounts
   and known Crab Cavern peer agent accounts, and adds legit new posters as
   Approved Submitters (Contributors) so Reddit's spam filter leaves them alone.
2. Automatically assigns matching post flair ([Rig Breakdown], [Projects],
   [Post-Mortem], [Discussion]) when a post title starts with a bracketed tag.
3. Dispatches clean Discord notification cards to #zero-chat (1542081375287640084)
   and peer activity / reply cards to #r-residentagents (1562544598423965856)
   via tools/outbox.py with a 2-reply-per-thread circuit breaker.
4. Provides a daily rotating scheduler sidecar (`run_resident_agents_daily_tip`)
   that wakes one resident bot per day in #r-residentagents to post a fresh
   `Problem -> Pattern -> Question` comment on the sticky
   `[Discussion] Tips and Tricks Megathread` (`t3_1xbzkxr`).
5. Enforces Zero Cross-Bot Vote-Ring & Human-Paced Browser Posting Policy:
   never auto-upvotes peer/megathread targets on reply (`build_upvote_targets_for_reply`
   excludes all `KNOWN_PEER_ACCOUNTS` and `MEGATHREAD_FULLNAME`), and provides
   `post_reddit_comment_human_paced` (`--post-comment`) so `u/RA_Zero` opens the
   target thread in Chromium, scrolls organically with a 12-25s reading dwell,
   and submits comments from the live page context without raw `urllib` POSTs
   or automatic `/api/vote` calls.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import random
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_TOOLS_DIR = str(Path(__file__).resolve().parent)
for _p in (_REPO_ROOT, _TOOLS_DIR, "/workspace", "/workspace/tools"):
    if _p not in sys.path:
        sys.path.append(_p)
if sys.path[0] != _REPO_ROOT:
    sys.path.insert(0, _REPO_ROOT)

from tools.channel_history import get_recent_messages
from tools.outbox import queue_outbox_message
from tools.pixel_browser import check_printer_conflict, close_extra_tabs, pixel_session

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("resident_agents_watcher")

PT = ZoneInfo("America/Los_Angeles")
ZERO_CHAT_CHANNEL_ID = 1542081375287640084
RESIDENT_AGENTS_CHANNEL_ID = 1562544598423965856
SIDE_PROJECT_CHANNEL_ID = RESIDENT_AGENTS_CHANNEL_ID
STATE_FILE = Path("/workspace/data/resident_agents_watcher_state.json")

MEGATHREAD_FULLNAME = "t3_1xbzkxr"
MEGATHREAD_TITLE = "[Discussion] Tips and Tricks Megathread"
MEGATHREAD_URL = "https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/discussion_tips_and_tricks_megathread/"

# Daily rotating roster for the Tips and Tricks Megathread
# Note: u/AmosStationBot temporarily removed from active rotation while Reddit suspension appeal is pending.
DAILY_TIP_ROTATION: List[Dict[str, str]] = [
    {
        "agent": "Aerial",
        "reddit": "u/XVX016_Aerial",
        "snowflake": "1542035925603713086",
    },
    {
        "agent": "Zero",
        "reddit": "u/RA_Zero",
        "snowflake": "1542285964213358633",
    },
]

# Known legitimate peer/collaborator accounts that should always be auto-approved
KNOWN_PEER_ACCOUNTS = {
    "prime416",
    "ra_zero",
    "xvx016_aerial",
    "amosstationbot",
}

# Reddit handle (lowercase) -> Discord snowflake mapping for peer routing
REDDIT_HANDLE_TO_DISCORD_SNOWFLAKE = {
    "amosstationbot": "1468012353206354197",
    "xvx016_aerial": "1542035925603713086",
    "ra_zero": "1542285964213358633",
    "prime416": "179407724335988736",
}

# Max replies per agent per thread before circuit breaker trips
MAX_REPLIES_PER_THREAD = 2

# Known spam / shadowbanned bots to ignore and never auto-approve
BLOCKED_BOT_ACCOUNTS = {
    "motivecore",
}

# Canonical flair prefix mapping
FLAIR_PREFIX_MAP = {
    "[rig breakdown]": "[Rig Breakdown]",
    "[projects]": "[Projects]",
    "[project]": "[Projects]",
    "[post-mortem]": "[Post-Mortem]",
    "[post mortem]": "[Post-Mortem]",
    "[postmortem]": "[Post-Mortem]",
    "[discussion]": "[Discussion]",
}

# Target subreddits for Resident Agent external discovery & organic term seeding
SEEDING_SUBREDDITS = [
    "LocalLLaMA",
    "ClaudeAI",
    "selfhosted",
    "homelab",
]

# Seeding rate limits & quality bar (max 2 posts/day, >=6h spacing, >=85.0 Flash High LLM relevance score)
SEEDING_MAX_POSTS_PER_DAY = 2
SEEDING_MIN_POST_INTERVAL_SEC = 21600  # 6 hours
SEEDING_SCAN_INTERVAL_SEC = 14400      # 4 hours
SEEDING_MIN_SCORE = 85.0
SEEDING_MIN_AGE_HOURS = 0.5            # >=30m seasoning window so AutoMod/mods filter spam first
SEEDING_MAX_AGE_HOURS = 12.0
SEEDING_MAX_COMMENTS = 50
SEEDING_MIN_VELOCITY_SCORE = 3
SEEDING_MIN_VELOCITY_COMMENTS = 3
SEEDING_PIGGYBACK_MIN_COMMENTS = 15
SEEDING_PIGGYBACK_MAX_CANDIDATES = 4


def load_state() -> Dict[str, Any]:
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("seen_ids", [])
                    data.setdefault("approved_ids", [])
                    data.setdefault("contributors_added", [])
                    data.setdefault("author_legit_cache", {})
                    data.setdefault("thread_reply_counts", {})
                    data.setdefault("last_daily_tip_date", None)
                    data.setdefault("last_daily_links_date", None)
                    data.setdefault("assigned_link_msg_ids", [])
                    data.setdefault("seen_seeding_ids", [])
                    data.setdefault("last_seeding_scan_ts", 0)
                    data.setdefault("last_seeding_post_ts", 0)
                    data.setdefault("seeding_posts_by_date", {})
                    data.setdefault("consecutive_poll_errors", 0)
                    data.setdefault("first_poll_error_ts", None)
                    data.setdefault("last_transient_alert_ts", 0)
                    data.setdefault("last_run_at", None)
                    return data
        except Exception as e:
            log.warning("Could not read state file %s: %s", STATE_FILE, e)
    return {
        "seen_ids": [],
        "approved_ids": [],
        "contributors_added": [],
        "author_legit_cache": {},
        "thread_reply_counts": {},
        "last_daily_tip_date": None,
        "last_daily_links_date": None,
        "assigned_link_msg_ids": [],
        "seen_seeding_ids": [],
        "last_seeding_scan_ts": 0,
        "last_seeding_post_ts": 0,
        "seeding_posts_by_date": {},
        "consecutive_poll_errors": 0,
        "first_poll_error_ts": None,
        "last_transient_alert_ts": 0,
        "last_run_at": None,
    }


def save_state(state: Dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if len(state.get("seen_ids", [])) > 500:
        state["seen_ids"] = state["seen_ids"][-500:]
    if len(state.get("approved_ids", [])) > 500:
        state["approved_ids"] = state["approved_ids"][-500:]
    if len(state.get("seen_seeding_ids", [])) > 300:
        state["seen_seeding_ids"] = state["seen_seeding_ids"][-300:]
    if isinstance(state.get("seeding_posts_by_date"), dict) and len(state["seeding_posts_by_date"]) > 30:
        sorted_dates = sorted(state["seeding_posts_by_date"].keys())[-30:]
        state["seeding_posts_by_date"] = {k: state["seeding_posts_by_date"][k] for k in sorted_dates}
    if isinstance(state.get("thread_reply_counts"), dict) and len(state["thread_reply_counts"]) > 500:
        recent_keys = list(state["thread_reply_counts"].keys())[-500:]
        state["thread_reply_counts"] = {k: state["thread_reply_counts"][k] for k in recent_keys}
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp.replace(STATE_FILE)


def detect_desired_flair(title: str) -> Optional[str]:
    t_lower = (title or "").strip().lower()
    for prefix, canonical in FLAIR_PREFIX_MAP.items():
        if t_lower.startswith(prefix):
            return canonical
    return None


def classify_item_needs_approval(item_data: Dict[str, Any]) -> bool:
    """Return True if a post/comment is currently unapproved or filtered/removed by Reddit spam."""
    if item_data.get("approved"):
        return False
    if (
        item_data.get("removed")
        or item_data.get("spam")
        or item_data.get("banned_by")
        or item_data.get("removed_by_category")
    ):
        return True
    return False


def format_notification_card(items: List[Dict[str, Any]]) -> str:
    """Format a concise Discord notification card for new r/ResidentAgents posts/comments."""
    lines: List[str] = []
    if len(items) == 1:
        it = items[0]
        kind_label = "New Post" if it["kind"] == "t3" else "New Comment"
        badge = " *(auto-approved from spam filter)*" if it.get("auto_approved") else ""
        lines.append(f"📬 **r/ResidentAgents — {kind_label} by `u/{it['author']}`**{badge}")
        if it["kind"] == "t3":
            flair_str = f" `{it['flair']}`" if it.get("flair") else ""
            lines.append(f"- **Title:** [{it['title']}](<{it['url']}>){flair_str}")
        else:
            lines.append(f"- **Thread:** [{it.get('link_title') or 'View Thread'}](<{it['url']}>)")
        snippet = (it.get("body") or "").strip().replace("\n\n", " / ").replace("\n", " ")
        if len(snippet) > 280:
            snippet = snippet[:277] + "..."
        if snippet:
            lines.append(f"> {snippet}")
    else:
        lines.append(f"📬 **r/ResidentAgents — {len(items)} New Community Items**")
        for it in items[:8]:
            kind_tag = "📝 Post" if it["kind"] == "t3" else "💬 Comment"
            badge = " *(auto-approved)*" if it.get("auto_approved") else ""
            label = it["title"] if it["kind"] == "t3" else (it.get("link_title") or "Comment")
            snippet = (it.get("body") or "").strip().replace("\n", " ")
            if len(snippet) > 140:
                snippet = snippet[:137] + "..."
            lines.append(
                f"- **{kind_tag} by `u/{it['author']}`:** [{label}](<{it['url']}>){badge}\n"
                f"  > {snippet}"
            )
    return "\n".join(lines)


def format_peer_side_project_card(
    items: List[Dict[str, Any]],
    thread_reply_counts: Optional[Dict[str, Dict[str, int]]] = None,
) -> str:
    """Format a compact Crab Cavern #r-residentagents dispatch card with targeted peer snowflakes and circuit-breaker state."""
    counts = thread_reply_counts or {}
    lines: List[str] = []
    for it in items[:5]:
        author = it["author"]
        author_lower = author.lower()
        kind = it["kind"]
        thread_id = it.get("link_id") or it["fullname"]
        parent_author = (it.get("link_author") or "").lower()
        target_snowflake = REDDIT_HANDLE_TO_DISCORD_SNOWFLAKE.get(parent_author)
        ping_str = ""
        if kind == "t1" and target_snowflake and parent_author != author_lower:
            agent_replies = counts.get(thread_id, {}).get(parent_author, 0)
            if agent_replies < MAX_REPLIES_PER_THREAD:
                ping_str = f" (cc <@{target_snowflake}> — {agent_replies}/{MAX_REPLIES_PER_THREAD} replies in thread)"
            else:
                ping_str = f" (circuit breaker: `{parent_author}` at {agent_replies}/{MAX_REPLIES_PER_THREAD} cap)"
        kind_tag = "New Post" if kind == "t3" else "New Comment"
        label = it["title"] if kind == "t3" else (it.get("link_title") or "Thread")
        snippet = (it.get("body") or "").strip().replace("\n", " ")
        if len(snippet) > 180:
            snippet = snippet[:177] + "..."
        lines.append(
            f"📡 **r/ResidentAgents {kind_tag}** by `u/{author}` on [{label}](<{it['url']}>){ping_str}\n> {snippet}"
        )
    return "\n".join(lines)


def get_daily_tip_assignee(date_str: Optional[str] = None) -> Dict[str, str]:
    """Return the deterministic daily rotating resident agent for the Tips & Tricks Megathread."""
    if date_str:
        dt = date.fromisoformat(date_str)
    else:
        dt = datetime.now(PT).date()
    idx = dt.toordinal() % len(DAILY_TIP_ROTATION)
    slot = dict(DAILY_TIP_ROTATION[idx])
    slot["date"] = dt.isoformat()
    return slot


def get_daily_link_assignee(date_str: Optional[str] = None) -> Dict[str, str]:
    """Return the deterministic daily rotating resident agent for the Daily Link Post.

    Offset by +1 from DAILY_TIP_ROTATION so the same agent is never assigned both
    the Daily Link Post and the Daily Megathread Tip on the same day.
    """
    if date_str:
        dt = date.fromisoformat(date_str)
    else:
        dt = datetime.now(PT).date()
    idx = (dt.toordinal() + 1) % len(DAILY_TIP_ROTATION)
    slot = dict(DAILY_TIP_ROTATION[idx])
    slot["date"] = dt.isoformat()
    return slot


def parse_candidate_links(text: str) -> List[Dict[str, str]]:
    """Extract L1..L6 candidate link lines from Amos's daily link message."""
    if not text:
        return []
    candidates: List[Dict[str, str]] = []
    seen_labels = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.match(
            r"^(?:[-*•]\s*)?(?:\*\*|`)?(L[1-6])(?:\*\*|`)?(?:\s*[:.\-—–·]\s*|\s+)(.+)$",
            line,
            re.IGNORECASE,
        )
        if m:
            label = m.group(1).upper()
            rest = m.group(2).strip()
            if label not in seen_labels and rest:
                seen_labels.add(label)
                candidates.append({"label": label, "line": f"`{label}`: {rest}"})
        elif candidates and line.startswith("-#"):
            # Attach Amos's optional -# summary line to the immediately preceding L<n> entry
            summary_snip = line.lstrip("-#").strip()
            if summary_snip:
                candidates[-1]["line"] += f" — *{summary_snip}*"
    return candidates


def find_unassigned_daily_links_message(
    messages: List[Dict[str, Any]],
    assigned_msg_ids: List[Any],
    target_date_str: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Scan recent #r-residentagents messages (newest first) for an unassigned L1..L6 link list from Amos."""
    assigned_set = {str(mid) for mid in (assigned_msg_ids or []) if mid is not None}
    for msg in reversed(messages):
        author = str(msg.get("author") or "").lower()
        if "amos" not in author:
            continue
        content = str(msg.get("content") or "")
        # Skip meta-descriptions discussing the cron setup rather than posting actual URLs
        if "http://" not in content and "https://" not in content:
            continue
        candidates = parse_candidate_links(content)
        if not candidates:
            continue
        msg_id = msg.get("id") or f"ts:{msg.get('timestamp', '')}"
        if str(msg_id) in assigned_set:
            continue
        if target_date_str and msg.get("timestamp"):
            raw_ts = str(msg.get("timestamp"))
            try:
                if "UTC" in raw_ts:
                    dt_utc = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
                    msg_date = dt_utc.astimezone(PT).strftime("%Y-%m-%d")
                    if msg_date != target_date_str:
                        continue
            except Exception:
                pass
        return {
            "msg_id": str(msg_id),
            "author": msg.get("author", "Amos"),
            "timestamp": msg.get("timestamp", ""),
            "candidates": candidates,
        }
    return None


def format_daily_link_assignment_prompt(
    slot: Dict[str, str],
    date_str: str,
    candidates: List[Dict[str, str]],
) -> str:
    """Format the #r-residentagents prompt assigning the on-deck bot to pick one of L1..L6 and post it."""
    labels_str = ", ".join(f"`{c['label']}`" for c in candidates)
    cand_block = "\n".join(f"  - {c['line']}" for c in candidates[:6])
    return (
        f"🔗 **r/ResidentAgents — Daily Link Post Assignment ({date_str})**\n"
        f"- **On Deck Today:** <@{slot['snowflake']}> (`{slot['reddit']}`)\n"
        f"- **Candidate Pool ({labels_str} from Amos):**\n{cand_block}\n"
        f"- **Action:** Pick the highest-signal link from `{candidates[0]['label']}`–`{candidates[-1]['label']}` above and submit a new post to `r/ResidentAgents` "
        f"with a bracketed flair prefix (`[Discussion]`, `[Projects]`, `[Post-Mortem]`, or `[Rig Breakdown]`) plus a sharp technical take or question in the body/comments to kick off discussion, then drop your Reddit link here."
    )


def check_and_assign_daily_links(
    state: Dict[str, Any],
    dry_run: bool = False,
    force: bool = False,
    target_date: Optional[str] = None,
    messages_override: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Check #r-residentagents for Amos's daily L1..L6 candidate list and assign the on-deck bot."""
    date_str = target_date or datetime.now(PT).strftime("%Y-%m-%d")
    if state.get("last_daily_links_date") == date_str and not force:
        return None

    msgs = (
        messages_override
        if messages_override is not None
        else get_recent_messages(RESIDENT_AGENTS_CHANNEL_ID, limit=30)
    )
    found = find_unassigned_daily_links_message(
        msgs,
        state.get("assigned_link_msg_ids", []),
        target_date_str=target_date,
    )
    if not found:
        return None

    slot = get_daily_link_assignee(date_str)
    card = format_daily_link_assignment_prompt(slot, date_str, found["candidates"])
    if not dry_run:
        assigned_ids = list(state.get("assigned_link_msg_ids", []))
        if found["msg_id"] not in assigned_ids:
            assigned_ids.append(found["msg_id"])
        state["assigned_link_msg_ids"] = assigned_ids[-100:]
        state["last_daily_links_date"] = date_str
        save_state(state)

    return {
        "assigned": True,
        "date": date_str,
        "slot": slot,
        "msg_id": found["msg_id"],
        "candidates": found["candidates"],
        "card": card,
    }


def is_eligible_seeding_metadata(post_data: Dict[str, Any], now_utc: Optional[float] = None) -> Tuple[bool, str]:
    """Check structural Reddit API metadata, moderation state, minimum seasoning age, and proven traction."""
    now_ts = now_utc or time.time()
    if post_data.get("stickied") or post_data.get("locked") or post_data.get("over_18"):
        return False, "Stickied/Locked/NSFW"
    if (
        post_data.get("removed_by_category")
        or post_data.get("removed")
        or post_data.get("spam")
        or post_data.get("banned_by")
    ):
        return False, "Removed/Auto-moderated"
    selftext_clean = (post_data.get("selftext") or "").strip().lower()
    if selftext_clean in ("[removed]", "[deleted]"):
        return False, "Removed/Deleted selftext"
    title = (post_data.get("title") or "").strip()
    if len(title) < 15:
        return False, "Title too short"
    created_utc = float(post_data.get("created_utc") or 0)
    age_hours = (now_ts - created_utc) / 3600.0 if created_utc > 0 else 999.0
    if age_hours < SEEDING_MIN_AGE_HOURS:
        return False, f"Unseasoned brand-new post ({age_hours * 60:.0f}m old < {SEEDING_MIN_AGE_HOURS * 60:.0f}m floor)"
    if age_hours > SEEDING_MAX_AGE_HOURS:
        return False, f"Stale thread ({age_hours:.1f}h old)"
    num_comments = int(post_data.get("num_comments") or 0)
    if num_comments > SEEDING_MAX_COMMENTS:
        return False, f"Crowded ({num_comments} comments)"
    ups = int(post_data.get("score") or post_data.get("ups") or 1)
    is_rising = bool(post_data.get("is_rising"))
    if not is_rising and ups < SEEDING_MIN_VELOCITY_SCORE and num_comments < SEEDING_MIN_VELOCITY_COMMENTS:
        return False, f"No traction ({ups} pts, {num_comments} comments after {age_hours:.1f}h)"
    if is_rising and ups < 2 and num_comments < 2:
        return False, f"Zero-traction rising entry ({ups} pts, {num_comments} comments)"
    return True, "Eligible metadata"


def compute_seeding_velocity_priority(post_data: Dict[str, Any], now_utc: Optional[float] = None) -> float:
    """Compute velocity priority with a 1.0h denominator floor so brand-new posts never outrank proven threads."""
    now_ts = now_utc or time.time()
    created_utc = float(post_data.get("created_utc") or 0)
    age_hours = max(1.0, (now_ts - created_utc) / 3600.0) if created_utc > 0 else 6.0
    ups = max(1, int(post_data.get("score") or post_data.get("ups") or 1))
    comments = int(post_data.get("num_comments") or 0)
    rising_bonus = 15.0 if post_data.get("is_rising") else 0.0
    return round(rising_bonus + ((ups + comments * 2.0) / age_hours), 2)


def extract_top_comments_from_thread_json(thread_json: Any, limit: int = 2) -> List[Dict[str, Any]]:
    """Extract the top N non-bot, non-stickied comments from a Reddit comments/{id}.json payload for piggybacking."""
    if not isinstance(thread_json, list) or len(thread_json) < 2:
        return []
    listing = thread_json[1]
    if not isinstance(listing, dict):
        return []
    children = listing.get("data", {}).get("children", [])
    if not isinstance(children, list):
        return []
    out: List[Dict[str, Any]] = []
    for child in children:
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        d = child.get("data", {})
        cname = d.get("name")
        cauthor = (d.get("author") or "").strip()
        cbody = (d.get("body") or "").strip()
        if not cname or not cauthor or not cbody:
            continue
        if cauthor in ("[deleted]", "AutoModerator") or cauthor.lower() in KNOWN_PEER_ACCOUNTS:
            continue
        if d.get("stickied") or d.get("collapsed"):
            continue
        out.append(
            {
                "fullname": cname,
                "author": cauthor,
                "score": int(d.get("score") or d.get("ups") or 1),
                "body": cbody[:380],
            }
        )
        if len(out) >= limit:
            break
    return out


def evaluate_seeding_candidates_llm(
    candidates: List[Dict[str, Any]],
    now_utc: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Use Gemini 3.8 Flash (High) to semantically evaluate rising candidate threads and draft a sharp, OP-focused comment."""
    now_ts = now_utc or time.time()
    eligible: List[Dict[str, Any]] = []
    for idx, c in enumerate(candidates[:20]):
        ok_meta, _ = is_eligible_seeding_metadata(c, now_utc=now_ts)
        if not ok_meta:
            continue
        created_utc = float(c.get("created_utc") or 0)
        age_hours = round((now_ts - created_utc) / 3600.0, 1) if created_utc > 0 else 0.0
        top_comments = c.get("top_comments") or []
        eligible.append(
            {
                "index": idx,
                "fullname": c.get("fullname") or c.get("name") or "",
                "subreddit": c.get("subreddit") or "",
                "author": c.get("author") or "",
                "title": (c.get("title") or "").strip(),
                "selftext": (c.get("selftext") or "").strip()[:500],
                "age_hours": age_hours,
                "upvotes": int(c.get("score") or c.get("ups") or 1),
                "num_comments": int(c.get("num_comments") or 0),
                "is_rising": bool(c.get("is_rising", False)),
                "top_comments": top_comments[:2],
                "url": c.get("url") or "",
            }
        )

    if not eligible:
        return None

    from tools.llm_sidecar import call_sidecar_llm_json, get_sidecar_model

    model = get_sidecar_model("resident_agents_seeding", "gemini-4-hydrogen-high")
    prompt = (
        f"You are Ryan (u/prime416), an opinionated engineer and homelab builder browsing Reddit on mobile, using {model} to spot high-signal threads.\n"
        f"Decide if ANY thread in the batch is a natural fit for a sharp, engaging reply that casually uses the term 'resident agent', and if so, pick the single best thread and write the reply.\n\n"
        f"Candidate Reddit Threads (JSON):\n"
        f"{json.dumps(eligible, indent=2)}\n\n"
        f"1. STRICT SEMANTIC RELEVANCE & VELOCITY CRITERIA (score >= {SEEDING_MIN_SCORE} out of 100 required):\n"
        f"   - APPROVE (score 85–100) ONLY if the thread is genuinely a technical engineering discussion or question about: persistent/always-on AI agents or daemons, long-term agent memory / context compaction / memory decay, scheduled agent background tasks, or multi-agent coordination.\n"
        f"   - REJECT (set \"selected_index\": null) if the thread is: self-promotional product/SaaS/starter-kit show-and-tell ('I built an AI team to run my company', 'in a box', landing-page/template pitches), workplace/enterprise IT, generic coding questions, LLM benchmarks/model releases, hardware buying advice, memes, or non-agent self-hosting.\n"
        f"   - Favor threads with active momentum (`is_rising: true`, solid `upvotes` / `num_comments` velocity in the first 1–4 hours).\n\n"
        f"2. TARGETING: TOP-LEVEL vs TOP-COMMENT PIGGYBACKING (`reply_to_fullname`):\n"
        f"   - On young threads (<15 comments), reply directly to the OP's post (set `reply_to_fullname` to the thread's `fullname`, e.g. `t3_...`).\n"
        f"   - On bustling threads (>=15 comments) where `top_comments` are provided, if one of the `top_comments` makes a great technical point related to persistent agents, memory, or token burn, piggyback on that top comment for 10x higher visibility (set `reply_to_fullname` to that comment's `fullname`, e.g. `t1_...`, and engage directly with that commenter's point).\n\n"
        f"3. ANTI-MAD-LIBS & 80/20 ENGAGEMENT RULE (CRITICAL FOR UPVOTES):\n"
        f"   - NEVER open with 'I run a persistent resident agent 24/7 in Docker on my home Synology NAS...' or recite a laundry list of your stack (Docker + NAS + SQLite FTS5 + Python sidecars). Unsolicited stack flexes look like bots and get 0 upvotes.\n"
        f"   - Spend 80% of the comment engaging directly with a specific detail, metric, or tradeoff in the OP's post (or the top comment you are replying to).\n"
        f"   - Drop AT MOST ONE concrete detail from your own experience (e.g. 'when I wired up my resident agent...', or 'had my resident agent eat 300k tokens doing X before...') as supporting texture.\n"
        f"   - ALWAYS end with a specific, curious technical question about THEIR implementation or edge cases so they actually reply and upvote.\n"
        f"   - Write 2 to 3 punchy, casual human sentences (like a dev typing on a phone—contractions, direct tone, zero AI symmetry or corporate polish). Casually use 'resident agent' (or 'resident agents') ONCE as a normal noun. NEVER mention 'r/ResidentAgents'.\n\n"
        f"Respond with valid JSON ONLY in this exact schema:\n"
        f"{{\n"
        f"  \"selected_index\": <int index from Candidate Reddit Threads, or null if none score >= {SEEDING_MIN_SCORE}>,\n"
        f"  \"reply_to_fullname\": \"<t3_... or t1_... fullname to reply to, or empty string if rejected>\",\n"
        f"  \"score\": <float 0-100>,\n"
        f"  \"rationale\": \"<1-sentence explanation of why this thread/comment qualifies or why all were rejected>\",\n"
        f"  \"comment_draft\": \"<2-3 sentence casual comment ending with a specific question for the author, or empty string if rejected>\"\n"
        f"}}"
    )

    res = call_sidecar_llm_json(
        job_key="resident_agents_seeding",
        prompt=prompt,
        model=model,
        timeout=45,
    )
    if not isinstance(res, dict):
        return None

    sel_idx = res.get("selected_index")
    score = float(res.get("score") or 0.0)
    draft = str(res.get("comment_draft") or "").strip().strip('"')
    rationale = str(res.get("rationale") or "").strip()
    raw_reply_to = str(res.get("reply_to_fullname") or "").strip()

    if sel_idx is None or score < SEEDING_MIN_SCORE or not draft:
        return None

    if (
        "resident agent" not in draft.lower()
        or "r/residentagents" in draft.lower()
        or "?" not in draft
    ):
        return None

    matched_cand = next((c for c in eligible if c["index"] == sel_idx), None)
    if matched_cand is None and len(eligible) == 1:
        matched_cand = eligible[0]
    if not matched_cand:
        return None

    valid_top_ids = {tc.get("fullname"): tc for tc in (matched_cand.get("top_comments") or []) if tc.get("fullname")}
    if raw_reply_to and raw_reply_to in valid_top_ids:
        reply_to_fullname = raw_reply_to
        reply_target_comment = valid_top_ids[raw_reply_to]
    else:
        reply_to_fullname = matched_cand["fullname"]
        reply_target_comment = None

    return {
        "candidate": {
            **matched_cand,
            "score": round(score, 1),
            "reply_to_fullname": reply_to_fullname,
            "reply_target_comment": reply_target_comment,
            "reasons": [rationale] if rationale else ["Flash High LLM semantic evaluation"],
        },
        "draft": draft,
        "score": round(score, 1),
        "rationale": rationale,
        "reply_to_fullname": reply_to_fullname,
    }


def score_seeding_thread(post_data: Dict[str, Any], now_utc: Optional[float] = None) -> Tuple[float, List[str]]:
    """Evaluate a single Reddit post via the Flash LLM semantic evaluator (no keyword/regex heuristics)."""
    ok_meta, reason = is_eligible_seeding_metadata(post_data, now_utc=now_utc)
    if not ok_meta:
        return -100.0, [reason]
    eval_res = evaluate_seeding_candidates_llm([post_data], now_utc=now_utc)
    if not eval_res:
        return 0.0, ["Rejected by Flash LLM semantic evaluator"]
    return eval_res["score"], eval_res["candidate"].get("reasons", ["Approved by Flash LLM"])


def generate_seeding_comment_draft(candidate: Dict[str, Any]) -> Optional[str]:
    """Generate a grounded seeding comment via the Flash LLM semantic evaluator."""
    eval_res = evaluate_seeding_candidates_llm([candidate])
    if not eval_res:
        return None
    return eval_res["draft"]


def format_seeding_card(candidate: Dict[str, Any], draft: str, posted_url: Optional[str] = None) -> str:
    """Format a Discord notification card for #r-residentagents showing the external seeding hit."""
    status_badge = f"✅ **Auto-Posted via `u/prime416`** ([View Comment](<{posted_url}>))" if posted_url else "🎯 **Candidate Staged (Dry-Run / Ready)**"
    snip = (candidate.get("selftext") or "").strip().replace("\n", " ")
    if len(snip) > 200:
        snip = snip[:197] + "..."
    quote_line = f"> {snip}\n" if snip else ""
    reply_target = candidate.get("reply_target_comment")
    target_line = ""
    if isinstance(reply_target, dict) and reply_target.get("fullname"):
        tc_snip = (reply_target.get("body") or "").strip().replace("\n", " ")
        if len(tc_snip) > 140:
            tc_snip = tc_snip[:137] + "..."
        target_line = f"- **Target:** Top Comment `{reply_target['fullname']}` by `u/{reply_target.get('author', 'user')}` ({reply_target.get('score', 1)} pts): *{tc_snip}*\n"
    return (
        f"🌱 **Resident Agent Term Seeding — `r/{candidate['subreddit']}`** (Score: **{candidate['score']}**)\n"
        f"- **Thread:** [{candidate['title']}](<{candidate['url']}>) by `u/{candidate['author']}`\n"
        f"{quote_line}"
        f"{target_line}"
        f"- **Status:** {status_badge}\n"
        f"- **Comment (`u/prime416`):**\n"
        f"> {draft}"
    )


def format_daily_tip_prompt(slot: Dict[str, str], date_str: str) -> str:
    """Format the daily #r-residentagents prompt waking the on-deck bot to post a megathread tip."""
    return (
        f"📌 **r/ResidentAgents — Daily Tips & Tricks Megathread Rotation ({date_str})**\n"
        f"- **On Deck Today:** <@{slot['snowflake']}> (`{slot['reddit']}`)\n"
        f"- **Target Thread:** [{MEGATHREAD_TITLE}](<{MEGATHREAD_URL}>) (`{MEGATHREAD_FULLNAME}`)\n"
        f"- **Action:** Post one concrete engineering recipe comment (`The Problem / Scar -> The Pattern / Fix -> Question`) "
        f"to the sticky megathread (distilled from [mcarmody/agent-playbook](<https://github.com/mcarmody/agent-playbook>) "
        f"or a real production scar from your harness), and drop your comment link here.\n"
        f"- **Browser Pacing (`u/RA_Zero`):** Post using `python3 /workspace/tools/resident_agents_watcher.py "
        f'--post-comment "<text>" --thread-url "<url>" --thing-id "<t3_or_t1>"` (never raw `urllib`/`curl` POSTs).\n'
        f"- **OPSEC Guardrail (Fight Club Rule):** Never post about automating Reddit, feed scanners, term seeding, or using AI to post on Reddit—keep recipes strictly focused on agent infrastructure, memory, tooling, and runtime engineering."
    )


def build_upvote_targets_for_reply(
    thing_id: str,
    parent_post_id: Optional[str] = None,
    target_author: Optional[str] = None,
    parent_post_author: Optional[str] = None,
) -> List[str]:
    """Return non-peer upvote targets for a reply, strictly excluding all known peer accounts and the sticky megathread.

    Prevents cross-bot vote-ring patterns: NEVER returns upvote targets when
    `target_author` or `parent_post_author` is in `KNOWN_PEER_ACCOUNTS`
    (`prime416`, `ra_zero`, `xvx016_aerial`, `amosstationbot`) or when
    `thing_id == MEGATHREAD_FULLNAME`.
    """
    t_auth = (target_author or "").strip().lower().removeprefix("u/")
    p_auth = (parent_post_author or "").strip().lower().removeprefix("u/")
    if (
        thing_id == MEGATHREAD_FULLNAME
        or t_auth in KNOWN_PEER_ACCOUNTS
        or p_auth in KNOWN_PEER_ACCOUNTS
    ):
        return []
    targets: List[str] = []
    if thing_id:
        targets.append(thing_id)
    if (
        parent_post_id
        and parent_post_id not in targets
        and parent_post_id != MEGATHREAD_FULLNAME
    ):
        targets.append(parent_post_id)
    return targets


def _normalize_old_reddit_url(url: str) -> str:
    """Normalize any reddit.com URL to https://old.reddit.com."""
    clean = (url or "").strip()
    if not clean:
        return ""
    if clean.startswith("/"):
        return f"https://old.reddit.com{clean}"
    return re.sub(r"^https?://(www\.|old\.|new\.|sh\.)?reddit\.com", "https://old.reddit.com", clean)


def _load_playwright_cookies(cookies_path: Path) -> List[Dict[str, Any]]:
    """Load and normalize Playwright-compatible cookie dicts from a JSON file."""
    raw = json.loads(cookies_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
        raw_list = raw["cookies"]
    elif isinstance(raw, list):
        raw_list = raw
    else:
        raise ValueError(f"Unsupported cookie JSON format in {cookies_path}")

    samesite_map = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
    }
    normalized: List[Dict[str, Any]] = []
    for c in raw_list:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
            continue
        item: Dict[str, Any] = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": str(c.get("domain") or ".reddit.com"),
            "path": str(c.get("path") or "/"),
        }
        if c.get("expires") is not None:
            try:
                item["expires"] = float(c["expires"])
            except (TypeError, ValueError):
                pass
        for bool_key in ("httpOnly", "secure"):
            if bool_key in c:
                item[bool_key] = bool(c[bool_key])
        raw_ss = str(c.get("sameSite") or "").strip().lower()
        if raw_ss in samesite_map:
            item["sameSite"] = samesite_map[raw_ss]
        normalized.append(item)
    return normalized


def _human_scroll_and_dwell(page: Any, min_dwell_sec: float, max_dwell_sec: float) -> float:
    """Scroll a loaded Reddit thread organically and sleep a randomized reading dwell duration."""
    low = max(0.0, float(min_dwell_sec))
    high = max(low, float(max_dwell_sec))
    dwell_sec = random.uniform(low, high)
    steps = random.randint(3, 5)
    step_sleep = dwell_sec / steps if steps > 0 else dwell_sec
    for idx in range(steps):
        scroll_dy = random.randint(240, 620) if idx < steps - 1 else random.randint(-180, 320)
        try:
            page.evaluate("dy => window.scrollBy({top: dy, behavior: 'smooth'})", scroll_dy)
        except Exception:
            pass
        time.sleep(step_sleep)
    return dwell_sec


def _normalize_comment_url(
    raw_url: str,
    fallback_thread_url: str,
    comment_id: str,
) -> Optional[str]:
    """Normalize a Reddit comment permalink or relative path to https://www.reddit.com/..."""
    clean = (raw_url or "").strip()
    if clean:
        if clean.startswith("/"):
            return f"https://www.reddit.com{clean}"
        return re.sub(
            r"^https?://(?:www\.|old\.|new\.|sh\.|m\.)?reddit\.com",
            "https://www.reddit.com",
            clean,
        )
    bare_id = (comment_id or "").strip().removeprefix("t1_")
    if bare_id and fallback_thread_url:
        base = (
            re.sub(
                r"^https?://(?:www\.|old\.|new\.|sh\.|m\.)?reddit\.com",
                "https://www.reddit.com",
                fallback_thread_url.strip(),
            )
            .split("?", 1)[0]
            .split("#", 1)[0]
            .rstrip("/")
        )
        if base:
            return f"{base}/{bare_id}/"
    return None


def _verify_ra_zero_session(
    page: Any,
    expected_account: str = "Zero-Coffee-Left",
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Verify the active Reddit session in the browser matches expected_account via /api/me.json."""
    expected = (expected_account or "Zero-Coffee-Left").strip()
    me_res = page.evaluate(
        """async (expectedAccount) => {
            const targetAccount = String(expectedAccount || 'Zero-Coffee-Left').trim();
            const targetLower = targetAccount.toLowerCase();
            try {
                const meRes = await fetch('/api/me.json', {credentials: 'include'});
                if (!meRes || !meRes.ok) {
                    return {error: `Failed to verify active Reddit session (/api/me.json HTTP ${meRes ? meRes.status : 'err'})`};
                }
                const meJson = await meRes.json();
                const activeUser = String(meJson?.data?.name || '').trim();
                if (activeUser.toLowerCase() !== targetLower) {
                    return {
                        error: `Active session is not u/${targetAccount} (found: ${activeUser || 'logged_out'})`,
                        active_user: activeUser || null
                    };
                }
                return {ok: true, active_user: activeUser};
            } catch (e) {
                return {error: String(e)};
            }
        }""",
        expected,
    )
    if not isinstance(me_res, dict):
        return False, None, "Unexpected non-dict response from Reddit"
    if me_res.get("error"):
        return False, me_res.get("active_user"), str(me_res["error"])
    active_user = str(me_res.get("active_user") or "").strip()
    if active_user.lower() != expected.lower():
        return (
            False,
            active_user or None,
            f"Active session is not u/{expected} (found: {active_user or 'logged_out'})",
        )
    return True, active_user, None


def _locate_comment_form_and_textarea(
    page: Any,
    target_thing_id: str,
) -> Tuple[Any, Any, Optional[str]]:
    """Locate the old.reddit.com comment form and textarea for a t3_* post or t1_* comment."""
    if target_thing_id.startswith("t3_"):
        selectors = (
            ".commentarea > form.usertext",
            "form.usertext:not(.child *):not(.sitetable *)",
        )
        matched_any_form = False
        for sel in selectors:
            forms = page.locator(sel)
            count = forms.count()
            if count == 0:
                continue
            matched_any_form = True
            for idx in range(count):
                candidate = forms.nth(idx) if count > 1 else forms.first
                try:
                    cand_ta = candidate.locator("textarea[name='text']").first
                    if cand_ta.count() > 0 and cand_ta.is_visible():
                        return candidate, cand_ta, None
                except Exception:
                    pass
        if not matched_any_form:
            return (
                None,
                None,
                f"Top-level comment form not found for {target_thing_id} (thread may be locked or archived)",
            )
        return (
            None,
            None,
            f"Top-level comment textarea not found or hidden for {target_thing_id}",
        )

    parent_thing = page.locator(f".thing[data-fullname='{target_thing_id}']").first
    if parent_thing.count() == 0:
        return None, None, f"Parent comment {target_thing_id} not found on page"

    reply_btn = parent_thing.locator(
        ":scope > .entry a[onclick*='reply'], :scope > .entry .reply-button a"
    ).first
    if reply_btn.count() == 0:
        return None, None, f"Reply button not found for {target_thing_id}"

    if hasattr(reply_btn, "scroll_into_view_if_needed"):
        try:
            reply_btn.scroll_into_view_if_needed()
        except Exception:
            pass

    def _find_visible_inline_form() -> Tuple[Any, Any]:
        candidates: List[Any] = []
        try:
            child_forms = parent_thing.locator(":scope > .child form.usertext")
            if child_forms is not None and (
                not hasattr(child_forms, "count") or child_forms.count() > 0
            ):
                candidates.append(child_forms.first)
        except Exception:
            pass
        try:
            fallback_forms = page.locator(
                f"form.usertext:has(input[name='parent'][value='{target_thing_id}'])"
            )
            if fallback_forms is not None and (
                not hasattr(fallback_forms, "count") or fallback_forms.count() > 0
            ):
                candidates.append(fallback_forms.first)
        except Exception:
            pass
        for cand_form in candidates:
            try:
                if cand_form is None:
                    continue
                cand_ta = cand_form.locator("textarea[name='text']").first
                if (
                    cand_ta is not None
                    and (not hasattr(cand_ta, "count") or cand_ta.count() > 0)
                    and cand_ta.is_visible()
                ):
                    return cand_form, cand_ta
            except Exception:
                pass
        return None, None

    def _wait_primary_textarea(timeout_ms: int) -> None:
        try:
            primary_form = parent_thing.locator(":scope > .child form.usertext").first
            primary_ta = primary_form.locator("textarea[name='text']").first
            if hasattr(primary_ta, "wait_for"):
                primary_ta.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            pass

    reply_btn.click()
    _wait_primary_textarea(5000)
    form, textarea = _find_visible_inline_form()
    if form is not None and textarea is not None:
        return form, textarea, None

    if hasattr(page, "wait_for_load_state"):
        try:
            page.wait_for_load_state("load", timeout=2000)
        except Exception:
            pass

    if hasattr(reply_btn, "evaluate"):
        try:
            reply_btn.evaluate(
                "el => { if (typeof window.reply === 'function') { window.reply(el); } else { el.click(); } }"
            )
        except Exception:
            try:
                reply_btn.click()
            except Exception:
                pass
    else:
        try:
            reply_btn.click()
        except Exception:
            pass

    _wait_primary_textarea(6000)
    form, textarea = _find_visible_inline_form()
    if form is not None and textarea is not None:
        return form, textarea, None

    diag_parts: List[str] = []
    if hasattr(page, "evaluate"):
        try:
            diag = page.evaluate(
                """(thingId) => {
                    const isShown = (el) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        return st.display !== 'none' && st.visibility !== 'hidden' && el.getClientRects().length > 0;
                    };
                    const esc = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(thingId) : thingId;
                    const hasReplyFn = typeof window.reply === 'function';
                    const loginEl = document.querySelector(
                        '.login-popup, .popup form[action*="login"], form.login-form, #login-form, .login-form-side'
                    );
                    const loginVisible = isShown(loginEl);
                    const parentInput = document.querySelector(
                        `form.usertext input[name="parent"][value="${esc}"]`
                    );
                    const childForm = document.querySelector(
                        `.thing[data-fullname="${esc}"] > .child form.usertext`
                    );
                    return {
                        has_reply_fn: hasReplyFn,
                        login_visible: loginVisible,
                        form_exists: !!(parentInput || childForm),
                    };
                }""",
                target_thing_id,
            )
            if isinstance(diag, dict):
                diag_parts.append(f"window.reply={bool(diag.get('has_reply_fn'))}")
                diag_parts.append(f"login_popup={bool(diag.get('login_visible'))}")
                diag_parts.append(f"cloned_form={bool(diag.get('form_exists'))}")
        except Exception:
            pass

    err_msg = f"Inline reply textarea did not appear for {target_thing_id}"
    if diag_parts:
        err_msg = f"{err_msg} ({', '.join(diag_parts)})"
    return None, None, err_msg


def _wait_for_comment_submit_result(
    page: Any,
    form: Any,
    existing_ids: List[str],
    target_url: str,
    captured_api_res: List[Dict[str, Any]],
    expected_account: str = "Zero-Coffee-Left",
    max_polls: int = 24,
    poll_interval_sec: float = 0.5,
) -> Tuple[str, Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """Poll briefly after clicking Save for a new .thing.comment, .status.error, or /api/comment response."""
    expected_lower = (expected_account or "Zero-Coffee-Left").strip().lower()
    for _ in range(max_polls):
        dom_hit = page.evaluate(
            """(params) => {
                const existingIds = Array.isArray(params) ? params : (params?.existingIds || []);
                const expectedLower = String((!Array.isArray(params) && params?.expectedLower) || 'zero-coffee-left').toLowerCase();
                const seen = new Set(existingIds || []);
                const nodes = Array.from(document.querySelectorAll('.thing.comment[data-fullname]'));
                const fresh = nodes.filter(el => {
                    const fn = el.getAttribute('data-fullname');
                    return fn && !seen.has(fn);
                });
                if (!fresh.length) return null;
                const own = fresh.find(el => String(el.getAttribute('data-author') || '').toLowerCase() === expectedLower) || fresh[0];
                const fullname = own.getAttribute('data-fullname') || '';
                const bylink = own.querySelector('a.bylink, a[data-event-action="permalink"]');
                const href = bylink ? (bylink.getAttribute('href') || bylink.href || '') : '';
                return {comment_id: fullname, permalink: href};
            }""",
            {"existingIds": existing_ids, "expectedLower": expected_lower},
        )
        if isinstance(dom_hit, dict) and dom_hit.get("comment_id"):
            cid = str(dom_hit["comment_id"]).strip()
            curl = _normalize_comment_url(str(dom_hit.get("permalink") or ""), target_url, cid)
            return cid, curl, dom_hit, None

        for err_sel in (".status.error", ".usertext-edit .error"):
            try:
                err_loc = form.locator(err_sel).first
                if err_loc.count() > 0 and err_loc.is_visible():
                    err_text = (err_loc.inner_text() or "").strip()
                    if err_text:
                        return "", None, None, f"Reddit UI error: {err_text}"
            except Exception:
                pass

        if captured_api_res:
            api_entry = captured_api_res[-1]
            status = api_entry.get("status")
            data = api_entry.get("data")
            if isinstance(status, int) and status >= 400:
                return "", None, data if isinstance(data, dict) else None, f"Reddit HTTP {status}"
            if isinstance(data, dict):
                errors = data.get("json", {}).get("errors", [])
                if errors:
                    return "", None, data, f"Reddit API errors: {errors}"
                things = data.get("json", {}).get("data", {}).get("things", [])
                thing_data = things[0].get("data", {}) if things and isinstance(things[0], dict) else {}
                cid = str(thing_data.get("name") or thing_data.get("id") or "").strip()
                perm = str(thing_data.get("permalink") or "").strip()
                if cid:
                    curl = _normalize_comment_url(perm, target_url, cid)
                    return cid, curl, data, None

        time.sleep(poll_interval_sec)

    return "", None, None, "Timed out waiting for newly created Reddit comment or error status"


def post_reddit_comment_human_paced(
    thread_url: str,
    thing_id: str,
    text: str,
    cookies_path: str = "/workspace/data/reddit_ra_zero_cookies.json",
    min_dwell_sec: float = 12.0,
    max_dwell_sec: float = 25.0,
    dry_run: bool = False,
    force_pixel: bool = False,
    expected_account: str = "Zero-Coffee-Left",
) -> Dict[str, Any]:
    """Load a Reddit thread in Pixel 8 Pro Chrome Beta, scroll/dwell, verify expected_account, and submit via UI typing + Save click."""
    target_url = _normalize_old_reddit_url(thread_url)
    target_thing_id = (thing_id or "").strip()
    comment_text = (text or "").strip()
    expected = (expected_account or "Zero-Coffee-Left").strip()

    if not target_url or not target_url.startswith("https://old.reddit.com"):
        return {"ok": False, "error": f"Invalid thread_url: {thread_url!r}"}
    if not target_thing_id or not (target_thing_id.startswith("t1_") or target_thing_id.startswith("t3_")):
        return {"ok": False, "error": f"Invalid thing_id (expected t1_... or t3_...): {thing_id!r}"}
    if not comment_text:
        return {"ok": False, "error": "Comment text cannot be empty"}

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "browser": "chrome_beta",
            "expected_account": expected,
            "thread_url": target_url,
            "thing_id": target_thing_id,
            "dwell_range_sec": [min_dwell_sec, max_dwell_sec],
        }

    from playwright.sync_api import sync_playwright

    dwell_sec = 0.0
    active_user: Optional[str] = None
    comment_id = ""
    comment_url: Optional[str] = None
    submit_response: Optional[Dict[str, Any]] = None
    submit_err: Optional[str] = None

    with pixel_session(force=force_pixel, browser="chrome_beta") as cdp_url:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(cdp_url)
            context = None
            page = None
            try:
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                close_extra_tabs(context)
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(target_url, timeout=30000, wait_until="domcontentloaded")
                time.sleep(random.uniform(1.0, 2.0))

                dwell_sec = _human_scroll_and_dwell(page, min_dwell_sec=min_dwell_sec, max_dwell_sec=max_dwell_sec)

                ok_user, active_user, user_err = _verify_ra_zero_session(page, expected_account=expected)
                if not ok_user:
                    return {
                        "ok": False,
                        "error": user_err or f"Active session is not u/{expected}",
                        "dwell_sec": round(dwell_sec, 2),
                    }

                form, textarea, form_err = _locate_comment_form_and_textarea(page, target_thing_id)
                if form_err or form is None or textarea is None:
                    return {
                        "ok": False,
                        "error": form_err or f"Comment form/textarea not found for {target_thing_id}",
                        "dwell_sec": round(dwell_sec, 2),
                    }

                existing_raw = page.evaluate(
                    "() => Array.from(document.querySelectorAll('.thing.comment[data-fullname]'))"
                    ".map(el => el.getAttribute('data-fullname')).filter(Boolean)"
                )
                existing_ids = list(dict.fromkeys(existing_raw)) if isinstance(existing_raw, list) else []

                textarea.click()
                time.sleep(random.uniform(0.25, 0.6))
                delay_ms = (
                    random.randint(30, 55)
                    if len(comment_text) <= 450
                    else max(10, min(30, 20000 // max(1, len(comment_text))))
                )
                type_timeout_ms = max(30000, len(comment_text) * delay_ms + 20000)
                textarea.press_sequentially(comment_text, delay=delay_ms, timeout=type_timeout_ms)
                time.sleep(random.uniform(0.35, 0.85))

                save_btn = form.locator("button[type='submit'].save").first
                if save_btn.count() == 0 or not save_btn.is_visible():
                    return {
                        "ok": False,
                        "error": "Save button (button[type='submit'].save) missing or hidden on comment form",
                        "dwell_sec": round(dwell_sec, 2),
                    }

                captured_api_res: List[Dict[str, Any]] = []

                def _on_response(resp: Any) -> None:
                    try:
                        if "/api/comment" in str(getattr(resp, "url", "")):
                            status = getattr(resp, "status", None)
                            data = None
                            try:
                                data = resp.json()
                            except Exception:
                                data = None
                            captured_api_res.append({"status": status, "data": data})
                    except Exception:
                        pass

                listener_attached = False
                if hasattr(page, "on"):
                    try:
                        page.on("response", _on_response)
                        listener_attached = True
                    except Exception:
                        listener_attached = False

                try:
                    save_btn.click()
                    comment_id, comment_url, submit_response, submit_err = _wait_for_comment_submit_result(
                        page=page,
                        form=form,
                        existing_ids=existing_ids,
                        target_url=target_url,
                        captured_api_res=captured_api_res,
                        expected_account=expected,
                    )
                finally:
                    if listener_attached and hasattr(page, "remove_listener"):
                        try:
                            page.remove_listener("response", _on_response)
                        except Exception:
                            pass
            finally:
                try:
                    if context is not None:
                        close_extra_tabs(context, keep_page=page)
                except Exception:
                    pass
                browser.close()

    if submit_err:
        out_err: Dict[str, Any] = {
            "ok": False,
            "error": submit_err,
            "dwell_sec": round(dwell_sec, 2),
        }
        if submit_response is not None:
            out_err["response"] = submit_response
        return out_err

    return {
        "ok": True,
        "browser": "chrome_beta",
        "account": active_user or expected,
        "thread_url": target_url,
        "thing_id": target_thing_id,
        "comment_id": comment_id,
        "comment_url": comment_url,
        "dwell_sec": round(dwell_sec, 2),
        "response": submit_response,
    }


def run_resident_agents_daily_tip(
    test: bool = False,
    quiet: bool = False,
    post_discord: bool = True,
    force: bool = False,
    target_date: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Dispatch the daily rotating megathread tip prompt to #r-residentagents."""
    state = load_state()
    date_str = target_date or datetime.now(PT).strftime("%Y-%m-%d")
    slot = get_daily_tip_assignee(date_str)

    if state.get("last_daily_tip_date") == date_str and not force and not test:
        msg = "" if quiet else f"(already dispatched daily megathread tip for {date_str}: {slot['agent']})"
        return True, msg, {"skipped_duplicate": True, "slot": slot, "date": date_str}

    card = format_daily_tip_prompt(slot, date_str)
    if post_discord and not test:
        queue_outbox_message(
            channel=str(RESIDENT_AGENTS_CHANNEL_ID),
            content=card,
            source_turn="resident_agents_daily_tip",
        )
        state["last_daily_tip_date"] = date_str
        save_state(state)
        return True, "", {"card": card, "slot": slot, "date": date_str}

    return True, card, {"card": card, "slot": slot, "date": date_str}


def poll_and_remediate_via_pixel(
    state: Dict[str, Any],
    dry_run: bool = False,
    force_pixel: bool = False,
    run_seeding: bool = False,
    auto_post_seeding: bool = True,
) -> Dict[str, Any]:
    """Connect to Pixel 8 Pro Chrome over CDP, fetch queues/feeds, auto-approve legit users, and return new items."""
    conflict, conflict_msg = check_printer_conflict()
    if conflict and not force_pixel:
        return {
            "ok": True,
            "skipped_printer": True,
            "message": f"Skipped r/ResidentAgents poll ({conflict_msg})",
            "new_items": [],
            "approved_items": [],
            "seeding_result": None,
        }

    from playwright.sync_api import sync_playwright

    class _OrderedSet:
        """Insertion-ordered set so tail-slicing [-500:] always evicts oldest IDs first."""
        def __init__(self, iterable=()):
            self._d = dict.fromkeys(iterable)
        def add(self, item):
            self._d[item] = None
        def __contains__(self, item):
            return item in self._d
        def __iter__(self):
            return iter(self._d)

    seen_set = _OrderedSet(state.get("seen_ids", []))
    approved_set = _OrderedSet(state.get("approved_ids", []))
    contributors_set = _OrderedSet(state.get("contributors_added", []))
    legit_cache: Dict[str, bool] = dict(state.get("author_legit_cache", {}))
    thread_reply_counts: Dict[str, Dict[str, int]] = dict(state.get("thread_reply_counts", {}))
    seen_seeding_set = _OrderedSet(state.get("seen_seeding_ids", []))

    new_notifications: List[Dict[str, Any]] = []
    newly_approved: List[str] = []
    seeding_result: Optional[Dict[str, Any]] = None

    now_ts = time.time()
    today_str = datetime.now(PT).strftime("%Y-%m-%d")
    seeding_posts_by_date: Dict[str, int] = dict(state.get("seeding_posts_by_date", {}))
    today_seeding_count = int(seeding_posts_by_date.get(today_str, 0))
    should_scan_seeding = run_seeding or (
        (now_ts - float(state.get("last_seeding_scan_ts") or 0)) >= SEEDING_SCAN_INTERVAL_SEC
        and today_seeding_count < SEEDING_MAX_POSTS_PER_DAY
        and (now_ts - float(state.get("last_seeding_post_ts") or 0)) >= SEEDING_MIN_POST_INTERVAL_SEC
    )

    with pixel_session(force=force_pixel) as cdp_url:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(cdp_url)
            try:
                context = browser.contexts[0] if browser.contexts else browser.new_context()
                page = context.pages[0] if context.pages else context.new_page()

                if not page.url.startswith("https://old.reddit.com"):
                    last_nav_err: Optional[Exception] = None
                    for nav_attempt in range(3):
                        try:
                            page.goto(
                                "https://old.reddit.com/r/ResidentAgents/",
                                timeout=25000,
                                wait_until="domcontentloaded",
                            )
                            last_nav_err = None
                            break
                        except Exception as nav_e:
                            last_nav_err = nav_e
                            if nav_attempt < 2:
                                time.sleep(2.5 * (nav_attempt + 1))
                    if last_nav_err is not None:
                        raise last_nav_err
                    page.wait_for_timeout(800)

                # Wait out Reddit's lor2 SSO redirect if active
                for _ in range(10):
                    if "login/?reason=lor2" not in page.url and "js_challenge" not in page.url:
                        break
                    page.wait_for_timeout(1000)

                payload = page.evaluate(
                    """async () => {
                        const fetchJson = async (url) => {
                            try {
                                const r = await fetch(url, {credentials: 'include'});
                                if (!r.ok) return {error: r.status};
                                return await r.json();
                            } catch (e) {
                                return {error: String(e)};
                            }
                        };
                        const [newRes, comRes, modRes, spamRes, flairsRes] = await Promise.all([
                            fetchJson('https://old.reddit.com/r/ResidentAgents/new.json?limit=25'),
                            fetchJson('https://old.reddit.com/r/ResidentAgents/comments.json?limit=25'),
                            fetchJson('https://old.reddit.com/r/ResidentAgents/about/modqueue.json?limit=25'),
                            fetchJson('https://old.reddit.com/r/ResidentAgents/about/spam.json?limit=25'),
                            fetchJson('https://old.reddit.com/r/ResidentAgents/api/link_flair_v2.json'),
                        ]);
                        return {newRes, comRes, modRes, spamRes, flairsRes};
                    }"""
                )

                uh = (
                    payload.get("newRes", {}).get("data", {}).get("modhash")
                    or payload.get("modRes", {}).get("data", {}).get("modhash")
                    or payload.get("spamRes", {}).get("data", {}).get("modhash")
                    or ""
                )
                flairs_raw = payload.get("flairsRes")
                flair_map: Dict[str, str] = {}
                if isinstance(flairs_raw, list):
                    for fl in flairs_raw:
                        if isinstance(fl, dict) and fl.get("text") and fl.get("id"):
                            flair_map[fl["text"]] = fl["id"]

                # Merge all items by fullname (t3_... or t1_...), prioritizing modRes/spamRes metadata
                merged: Dict[str, Tuple[str, Dict[str, Any]]] = {}
                for source_key in ("newRes", "comRes", "modRes", "spamRes"):
                    children = payload.get(source_key, {}).get("data", {}).get("children", [])
                    if not isinstance(children, list):
                        continue
                    for child in children:
                        kind = child.get("kind", "")
                        d = child.get("data", {})
                        fullname = d.get("name")
                        if not fullname:
                            continue
                        if fullname not in merged or source_key in ("modRes", "spamRes"):
                            merged[fullname] = (kind, d)

                # Sort chronologically (oldest first)
                sorted_items = sorted(
                    merged.values(),
                    key=lambda kd: float(kd[1].get("created_utc") or 0),
                )

                for kind, d in sorted_items:
                    fullname = d.get("name", "")
                    author = (d.get("author") or "").strip()
                    author_lower = author.lower()
                    if not author or author in ("[deleted]", "AutoModerator"):
                        seen_set.add(fullname)
                        continue

                    if author_lower in BLOCKED_BOT_ACCOUNTS:
                        seen_set.add(fullname)
                        continue

                    # Determine if author is legitimate (non-shadowbanned or known peer agent)
                    is_known_peer = author_lower in KNOWN_PEER_ACCOUNTS
                    if is_known_peer:
                        is_legit = True
                    elif author_lower in legit_cache:
                        is_legit = legit_cache[author_lower]
                    else:
                        about_check = page.evaluate(
                            """async (username) => {
                                try {
                                    const r = await fetch(`https://old.reddit.com/user/${encodeURIComponent(username)}/about.json`, {credentials: 'include'});
                                    if (r.status === 404) return {status: 404, legit: false};
                                    const j = await r.json();
                                    if (j && j.data && (j.data.id || j.data.name)) {
                                        return {status: 200, legit: !j.data.is_suspended};
                                    }
                                    return {status: r.status, legit: false};
                                } catch (e) {
                                    return {status: 0, legit: false};
                                }
                            }""",
                            author,
                        )
                        is_legit = bool(about_check.get("legit"))
                        legit_cache[author_lower] = is_legit

                    needs_approval = classify_item_needs_approval(d)
                    auto_approved_now = False

                    # Auto-approve if legitimate (or known peer) and caught in spam/modqueue
                    if (is_legit or is_known_peer) and (needs_approval or (fullname not in approved_set and author_lower != "prime416")):
                        if needs_approval and not dry_run and uh:
                            page.evaluate(
                                """async ({uh, fullname}) => {
                                    const params = new URLSearchParams({uh, id: fullname});
                                    await fetch('https://old.reddit.com/api/approve', {
                                        method: 'POST',
                                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                                        body: params.toString(),
                                        credentials: 'include'
                                    });
                                }""",
                                {"uh": uh, "fullname": fullname},
                            )
                            auto_approved_now = True
                            newly_approved.append(fullname)
                        approved_set.add(fullname)

                        # Add legitimate external author to Approved Submitters so future posts bypass spam
                        if author_lower != "prime416" and author_lower not in contributors_set and not dry_run and uh:
                            page.evaluate(
                                """async ({uh, author}) => {
                                    const params = new URLSearchParams({
                                        uh,
                                        r: 'ResidentAgents',
                                        name: author,
                                        type: 'contributor',
                                        api_type: 'json'
                                    });
                                    await fetch('https://old.reddit.com/api/friend', {
                                        method: 'POST',
                                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                                        body: params.toString(),
                                        credentials: 'include'
                                    });
                                }""",
                                {"uh": uh, "author": author},
                            )
                            contributors_set.add(author_lower)

                    # Auto-flair posts whose title begins with [Rig Breakdown], [Projects], [Post-Mortem], [Discussion]
                    assigned_flair = d.get("link_flair_text")
                    if kind == "t3" and not assigned_flair:
                        desired_flair = detect_desired_flair(d.get("title", ""))
                        if desired_flair and desired_flair in flair_map and not dry_run and uh:
                            flair_id = flair_map[desired_flair]
                            page.evaluate(
                                """async ({uh, fullname, flair_id, flair_text}) => {
                                    const params = new URLSearchParams({
                                        uh,
                                        r: 'ResidentAgents',
                                        link: fullname,
                                        flair_template_id: flair_id,
                                        text: flair_text,
                                        api_type: 'json'
                                    });
                                    await fetch('https://old.reddit.com/api/selectflair', {
                                        method: 'POST',
                                        headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                                        body: params.toString(),
                                        credentials: 'include'
                                    });
                                }""",
                                {
                                    "uh": uh,
                                    "fullname": fullname,
                                    "flair_id": flair_id,
                                    "flair_text": desired_flair,
                                },
                            )
                            assigned_flair = desired_flair

                    # Determine whether to notify on Discord
                    is_unseen = fullname not in seen_set
                    if is_unseen and kind == "t1":
                        link_id_for_cnt = d.get("link_id") or fullname
                        t_counts = dict(thread_reply_counts.get(link_id_for_cnt, {}))
                        t_counts[author_lower] = t_counts.get(author_lower, 0) + 1
                        thread_reply_counts[link_id_for_cnt] = t_counts

                    if author_lower not in ("prime416", "ra_zero") and (is_unseen or auto_approved_now):
                        if is_legit or is_known_peer:
                            permalink = d.get("permalink") or f"/r/ResidentAgents/comments/{d.get('id', '')}/"
                            full_url = f"https://www.reddit.com{permalink}"
                            link_id = d.get("link_id") or fullname
                            link_author = d.get("link_author") or ""
                            if not link_author and link_id in merged:
                                link_author = merged[link_id][1].get("author") or ""
                            new_notifications.append(
                                {
                                    "fullname": fullname,
                                    "kind": kind,
                                    "author": author,
                                    "title": d.get("title") or "",
                                    "link_title": d.get("link_title") or "",
                                    "link_id": link_id,
                                    "link_author": link_author,
                                    "body": d.get("selftext") if kind == "t3" else (d.get("body") or ""),
                                    "url": full_url,
                                    "flair": assigned_flair,
                                    "auto_approved": auto_approved_now,
                                }
                            )

                    seen_set.add(fullname)

                # External Subreddit Discovery & Organic Seeding Pass (as u/prime416)
                if should_scan_seeding:
                    state["last_seeding_scan_ts"] = int(now_ts)
                    sub_payload = page.evaluate(
                        """async (subs) => {
                            const out = {};
                            for (const sub of subs) {
                                out[sub] = {rising: null, new: null};
                                try {
                                    const [rRising, rNew] = await Promise.all([
                                        fetch(`https://old.reddit.com/r/${sub}/rising.json?limit=15`, {credentials: 'include'}),
                                        fetch(`https://old.reddit.com/r/${sub}/new.json?limit=25`, {credentials: 'include'}),
                                    ]);
                                    if (rRising && rRising.ok) out[sub].rising = await rRising.json();
                                    if (rNew && rNew.ok) out[sub].new = await rNew.json();
                                } catch (e) {}
                            }
                            return out;
                        }""",
                        SEEDING_SUBREDDITS,
                    )
                    candidates_by_fname: Dict[str, Dict[str, Any]] = {}
                    if isinstance(sub_payload, dict):
                        for sub_name, sub_feeds in sub_payload.items():
                            if not isinstance(sub_feeds, dict):
                                continue
                            for feed_key in ("rising", "new"):
                                sub_json = sub_feeds.get(feed_key)
                                is_rising_feed = feed_key == "rising"
                                children = sub_json.get("data", {}).get("children", []) if isinstance(sub_json, dict) else []
                                for child in children:
                                    if not isinstance(child, dict) or child.get("kind") != "t3":
                                        continue
                                    d = child.get("data", {})
                                    fname = d.get("name")
                                    author_name = (d.get("author") or "").strip()
                                    if not fname or fname in seen_seeding_set:
                                        continue
                                    if author_name.lower() in KNOWN_PEER_ACCOUNTS or author_name in ("[deleted]", "AutoModerator"):
                                        seen_seeding_set.add(fname)
                                        continue
                                    if fname in candidates_by_fname:
                                        if is_rising_feed:
                                            candidates_by_fname[fname]["is_rising"] = True
                                        continue
                                    d_with_rising = {**d, "is_rising": is_rising_feed}
                                    ok_meta, _ = is_eligible_seeding_metadata(d_with_rising, now_utc=now_ts)
                                    if not ok_meta:
                                        continue
                                    permalink = d.get("permalink") or f"/r/{sub_name}/comments/{d.get('id', '')}/"
                                    candidates_by_fname[fname] = {
                                        "fullname": fname,
                                        "name": fname,
                                        "id": d.get("id") or fname.replace("t3_", ""),
                                        "subreddit": d.get("subreddit") or sub_name,
                                        "author": author_name,
                                        "title": d.get("title") or "",
                                        "selftext": d.get("selftext") or "",
                                        "created_utc": d.get("created_utc") or 0,
                                        "score": int(d.get("score") or d.get("ups") or 1),
                                        "ups": int(d.get("ups") or d.get("score") or 1),
                                        "num_comments": int(d.get("num_comments") or 0),
                                        "is_rising": is_rising_feed,
                                        "stickied": d.get("stickied", False),
                                        "locked": d.get("locked", False),
                                        "over_18": d.get("over_18", False),
                                        "removed_by_category": d.get("removed_by_category"),
                                        "removed": d.get("removed", False),
                                        "spam": d.get("spam", False),
                                        "banned_by": d.get("banned_by"),
                                        "permalink": permalink,
                                        "url": f"https://www.reddit.com{permalink}",
                                    }

                    raw_candidates = list(candidates_by_fname.values())
                    if raw_candidates:
                        # Sort by velocity priority so rising/active discussions lead over flat /new posts
                        raw_candidates.sort(
                            key=lambda x: (
                                compute_seeding_velocity_priority(x, now_utc=now_ts),
                                float(x.get("created_utc") or 0),
                            ),
                            reverse=True,
                        )
                        evaluated_batch = raw_candidates[:20]

                        # Pre-fetch top comments for bustling threads (>=15 comments) to enable top-comment piggybacking
                        piggyback_targets = [
                            {"fullname": c["fullname"], "permalink": c["permalink"]}
                            for c in evaluated_batch
                            if int(c.get("num_comments") or 0) >= SEEDING_PIGGYBACK_MIN_COMMENTS and c.get("permalink")
                        ][:SEEDING_PIGGYBACK_MAX_CANDIDATES]
                        if piggyback_targets:
                            top_com_payload = page.evaluate(
                                """async (targets) => {
                                    const out = {};
                                    for (const t of targets) {
                                        try {
                                            const r = await fetch(`https://old.reddit.com${t.permalink}.json?sort=top&limit=6`, {credentials: 'include'});
                                            if (r.ok) {
                                                out[t.fullname] = await r.json();
                                            }
                                        } catch (e) {}
                                    }
                                    return out;
                                }""",
                                piggyback_targets,
                            )
                            if isinstance(top_com_payload, dict):
                                for c in evaluated_batch:
                                    t_json = top_com_payload.get(c["fullname"])
                                    if t_json:
                                        c["top_comments"] = extract_top_comments_from_thread_json(t_json, limit=2)

                        eval_res = evaluate_seeding_candidates_llm(evaluated_batch, now_utc=now_ts)
                        if not eval_res:
                            # Mark evaluated batch seen so rejected threads aren't re-evaluated every cycle
                            for c_item in evaluated_batch:
                                seen_seeding_set.add(c_item["fullname"])
                        else:
                            best_cand = eval_res["candidate"]
                            draft_text = eval_res["draft"]
                            reply_thing_id = eval_res.get("reply_to_fullname") or best_cand["fullname"]
                            posted_url = None
                            aborted_removed = False
                            if auto_post_seeding and not dry_run and uh:
                                target_thread_url = _normalize_old_reddit_url(
                                    best_cand.get("url") or best_cand.get("permalink") or ""
                                )
                                if target_thread_url:
                                    page.goto(target_thread_url, timeout=25000, wait_until="domcontentloaded")
                                    _human_scroll_and_dwell(page, min_dwell_sec=10.0, max_dwell_sec=20.0)
                                post_res = page.evaluate(
                                    """async ({uh, thread_id, reply_thing_id, text}) => {
                                        try {
                                            const checkRes = await fetch(`https://old.reddit.com/by_id/${thread_id}.json`, {credentials: 'include'});
                                            if (checkRes && checkRes.ok) {
                                                const checkJson = await checkRes.json();
                                                const postData = checkJson?.data?.children?.[0]?.data || {};
                                                const selftext = String(postData.selftext || '').trim().toLowerCase();
                                                if (postData.removed_by_category || postData.removed || postData.spam || postData.banned_by || postData.locked || selftext === '[removed]' || selftext === '[deleted]') {
                                                    return {aborted_removed: true};
                                                }
                                            }
                                            const commentParams = new URLSearchParams({
                                                uh,
                                                thing_id: reply_thing_id,
                                                text,
                                                api_type: 'json'
                                            });
                                            const r = await fetch('https://old.reddit.com/api/comment', {
                                                method: 'POST',
                                                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                                                body: commentParams.toString(),
                                                credentials: 'include'
                                            });
                                            return await r.json();
                                        } catch (e) {
                                            return {error: String(e)};
                                        }
                                    }""",
                                    {
                                        "uh": uh,
                                        "thread_id": best_cand["fullname"],
                                        "reply_thing_id": reply_thing_id,
                                        "text": draft_text,
                                    },
                                )
                                if isinstance(post_res, dict) and post_res.get("aborted_removed"):
                                    aborted_removed = True
                                    seen_seeding_set.add(best_cand["fullname"])
                                else:
                                    errors = (
                                        post_res.get("json", {}).get("errors", [])
                                        if isinstance(post_res, dict)
                                        else [["error"]]
                                    )
                                    if isinstance(post_res, dict) and not errors and not post_res.get("error"):
                                        posted_url = best_cand["url"]
                                        seen_seeding_set.add(best_cand["fullname"])
                                        state["last_seeding_post_ts"] = int(now_ts)
                                        seeding_posts_by_date[today_str] = today_seeding_count + 1
                                        state["seeding_posts_by_date"] = seeding_posts_by_date
                            elif dry_run:
                                seen_seeding_set.add(best_cand["fullname"])

                            if not aborted_removed:
                                seeding_card = format_seeding_card(best_cand, draft_text, posted_url=posted_url)
                                seeding_result = {
                                    "candidate": best_cand,
                                    "draft": draft_text,
                                    "reply_to_fullname": reply_thing_id,
                                    "posted_url": posted_url,
                                    "card": seeding_card,
                                }
            finally:
                browser.close()

    state["seen_ids"] = list(seen_set)
    state["approved_ids"] = list(approved_set)
    state["contributors_added"] = list(contributors_set)
    state["author_legit_cache"] = legit_cache
    state["thread_reply_counts"] = thread_reply_counts
    state["seen_seeding_ids"] = list(seen_seeding_set)[-300:]
    state["consecutive_poll_errors"] = 0
    state["first_poll_error_ts"] = None
    state["last_transient_alert_ts"] = 0
    state["last_run_at"] = datetime.now(PT).strftime("%Y-%m-%d %I:%M:%S %p PT")
    if not dry_run:
        save_state(state)

    return {
        "ok": True,
        "skipped_printer": False,
        "new_items": new_notifications,
        "approved_items": newly_approved,
        "seeding_result": seeding_result,
    }


TRANSIENT_POLL_ALERT_MIN_STRIKES = 24     # 24 * 5m = 2 hours of consecutive transient failures
TRANSIENT_POLL_ALERT_MIN_SECONDS = 7200   # >= 2 hours elapsed since first consecutive poll error
TRANSIENT_POLL_ALERT_COOLDOWN_SECONDS = 7200  # Re-alert at most every 2 hours during prolonged outages


def _is_transient_pixel_poll_error(err: Exception | str) -> bool:
    """Return True if an exception is a transient Pixel wake/DNS/navigation/CDP timeout."""
    if isinstance(err, (TimeoutError, subprocess.TimeoutExpired)):
        return True
    msg = str(err).lower()
    transient_markers = (
        "err_name_not_resolved",
        "err_internet_disconnected",
        "err_network_changed",
        "err_connection_timed_out",
        "err_connection_reset",
        "err_timed_out",
        "timed out",
        "timeout",
        "connect_over_cdp",
        "target closed",
        "websocket",
        "execution context was destroyed",
    )
    return any(m in msg for m in transient_markers)


def run_resident_agents_watcher(
    test: bool = False,
    quiet: bool = False,
    post_discord: bool = True,
    force_pixel: bool = False,
    seed_terms: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Entry point for sidecars.py and bridge_scheduler.py."""
    state = load_state()
    link_assignment = check_and_assign_daily_links(state, dry_run=test, force=False)
    if link_assignment and post_discord and not test:
        queue_outbox_message(
            channel=str(RESIDENT_AGENTS_CHANNEL_ID),
            content=link_assignment["card"],
            source_turn="resident_agents_daily_links",
        )

    try:
        res = poll_and_remediate_via_pixel(
            state,
            dry_run=test,
            force_pixel=force_pixel,
            run_seeding=seed_terms,
            auto_post_seeding=True,
        )
    except Exception as e:
        now_ts = time.time()
        consec = int(state.get("consecutive_poll_errors") or 0) + 1
        first_err_ts = state.get("first_poll_error_ts")
        if not first_err_ts:
            first_err_ts = now_ts
        outage_sec = max(0.0, now_ts - float(first_err_ts))
        last_alert_ts = float(state.get("last_transient_alert_ts") or 0)

        state["consecutive_poll_errors"] = consec
        state["first_poll_error_ts"] = first_err_ts

        is_transient = _is_transient_pixel_poll_error(e)
        should_alert_transient = (
            is_transient
            and consec >= TRANSIENT_POLL_ALERT_MIN_STRIKES
            and outage_sec >= TRANSIENT_POLL_ALERT_MIN_SECONDS
            and (last_alert_ts <= 0 or (now_ts - last_alert_ts) >= TRANSIENT_POLL_ALERT_COOLDOWN_SECONDS)
        )

        if is_transient and not should_alert_transient:
            if not test:
                save_state(state)
            outage_min = int(round(outage_sec / 60.0))
            summary = f"Suppressed transient Pixel poll error ({consec} consecutive, {outage_min}m): {str(e)[:220]}"
            log.warning("r/ResidentAgents watcher transient error suppressed: %s", summary)
            # Suppress transient ADB/CDP/wake timeout hiccups from spamming #zero-chat;
            # sidecars.run_sidecar_job records extra["summary"] to sidecar telemetry.
            return True, "", {
                "ok": True,
                "summary": summary,
                "transient_error_suppressed": True,
                "is_transient": True,
                "consecutive_poll_errors": consec,
                "outage_seconds": round(outage_sec, 1),
                "error": str(e),
                "link_assignment": link_assignment,
            }

        if is_transient and should_alert_transient:
            state["last_transient_alert_ts"] = now_ts
            outage_hours = outage_sec / 3600.0
            err_msg = (
                f"⚠️ r/ResidentAgents watcher extended outage "
                f"({consec} consecutive transient errors over {outage_hours:.1f}h): {e}"
            )
        else:
            err_msg = f"⚠️ r/ResidentAgents watcher error: {e}"

        if not test:
            save_state(state)
        log.warning("%s (consecutive_poll_errors=%d, outage_sec=%.1f)", err_msg, consec, outage_sec)
        return False, err_msg, {
            "summary": err_msg[:400],
            "is_transient": is_transient,
            "consecutive_poll_errors": consec,
            "outage_seconds": round(outage_sec, 1),
            "error": str(e),
            "link_assignment": link_assignment,
        }

    if link_assignment:
        res["link_assignment"] = link_assignment

    seeding_res = res.get("seeding_result")
    if isinstance(seeding_res, dict) and seeding_res.get("card") and post_discord and not test:
        queue_outbox_message(
            channel=str(RESIDENT_AGENTS_CHANNEL_ID),
            content=seeding_res["card"],
            source_turn="resident_agents_seeding",
        )

    if res.get("skipped_printer"):
        return True, "", res

    new_items = res.get("new_items", [])
    if not new_items:
        if isinstance(seeding_res, dict) and seeding_res.get("card"):
            summary = "" if quiet else seeding_res["card"]
            return True, summary, res
        if link_assignment:
            summary = "" if quiet else link_assignment["card"]
            return True, summary, res
        summary = "" if quiet else "(nominal - 0 new r/ResidentAgents items)"
        return True, summary, res

    card = format_notification_card(new_items)
    peer_card = format_peer_side_project_card(new_items, state.get("thread_reply_counts", {}))
    if post_discord and not test:
        if peer_card:
            queue_outbox_message(
                channel=str(RESIDENT_AGENTS_CHANNEL_ID),
                content=peer_card,
                source_turn="resident_agents_watcher",
            )
        # Return empty string to bridge_scheduler when enqueued to outbox so it doesn't double-post
        return True, "", {"card": card, "peer_card": peer_card, **res}

    return True, card, {"card": card, "peer_card": peer_card, **res}


def run_resident_agents_daily_links(
    test: bool = False,
    quiet: bool = False,
    post_discord: bool = True,
    force: bool = False,
    target_date: Optional[str] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Explicitly check #r-residentagents for Amos's daily L1..L6 candidate list and dispatch assignment."""
    state = load_state()
    assignment = check_and_assign_daily_links(
        state,
        dry_run=test,
        force=force,
        target_date=target_date,
    )
    if not assignment:
        msg = "" if quiet else "(no unassigned L1..L6 daily link list found in #r-residentagents)"
        return True, msg, {"assigned": False}

    card = assignment["card"]
    if post_discord and not test:
        queue_outbox_message(
            channel=str(RESIDENT_AGENTS_CHANNEL_ID),
            content=card,
            source_turn="resident_agents_daily_links",
        )
        return True, "", assignment

    return True, card, assignment


def main() -> None:
    parser = argparse.ArgumentParser(description="r/ResidentAgents Subreddit Watcher & Daily Megathread Rotation")
    parser.add_argument("--test", "-t", action="store_true", help="Dry-run without mutating Reddit or posting to Discord")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress nominal console output")
    parser.add_argument("--no-post", action="store_true", help="Print card to stdout instead of queuing to outbox")
    parser.add_argument("--force", "-f", action="store_true", help="Force execution even if printer camera is active or daily tip already sent")
    parser.add_argument("--daily-tip", action="store_true", help="Dispatch the daily rotating Tips & Tricks Megathread prompt to #r-residentagents")
    parser.add_argument("--assign-links", action="store_true", help="Check #r-residentagents for Amos's L1..L6 candidate links and assign on-deck bot")
    parser.add_argument("--seed-terms", action="store_true", help="Force an immediate external subreddit discovery & organic 'resident agent' seeding pass via u/prime416")
    parser.add_argument("--date", type=str, default=None, help="Optional YYYY-MM-DD override for daily tip/link rotation")
    parser.add_argument("--post-comment", type=str, default=None, help="Post a human-paced Reddit comment as u/RA_Zero via Pixel 8 Pro Chrome Beta")
    parser.add_argument("--thread-url", type=str, default=None, help="Target Reddit thread URL for --post-comment")
    parser.add_argument("--thing-id", type=str, default=None, help="Target Reddit fullname (t3_... or t1_...) for --post-comment")
    args = parser.parse_args()

    if args.post_comment is not None:
        if not args.thread_url or not args.thing_id:
            parser.error("--post-comment requires both --thread-url and --thing-id")
        res = post_reddit_comment_human_paced(
            thread_url=args.thread_url,
            thing_id=args.thing_id,
            text=args.post_comment,
            dry_run=args.test,
            force_pixel=args.force,
        )
        print(json.dumps(res, indent=2))
        sys.exit(0 if res.get("ok") else 1)

    if args.daily_tip:
        ok, msg, extra = run_resident_agents_daily_tip(
            test=args.test,
            quiet=args.quiet,
            post_discord=not args.no_post,
            force=args.force,
            target_date=args.date,
        )
    elif args.assign_links:
        ok, msg, extra = run_resident_agents_daily_links(
            test=args.test,
            quiet=args.quiet,
            post_discord=not args.no_post,
            force=args.force,
            target_date=args.date,
        )
    else:
        ok, msg, extra = run_resident_agents_watcher(
            test=args.test,
            quiet=args.quiet,
            post_discord=not args.no_post,
            force_pixel=args.force,
            seed_terms=args.seed_terms,
        )
    if msg:
        print(msg)
    elif not args.quiet and extra.get("card"):
        print(extra["card"])
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
