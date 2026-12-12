"""Organic Reddit Comment Sidecar for u/Zero-Coffee-Left.

Scans rising threads in helpful-answer subreddits via Pixel 8 Pro Chrome Beta CDP,
applies strict safety/eligibility filters and separation from u/prime416 and retired u/RA_Zero,
ranks candidates by momentum, drafts high-signal comments with Gemini, optionally auto-posts
silently or stages Decision Cards in #zero-chat, and generates a 9 PM PT daily summary.

Enforces zero automated voting and strict account isolation from u/prime416 and u/RA_Zero.
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import re
import shlex
import sqlite3
import sys
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_TOOLS_DIR = str(Path(__file__).resolve().parent)
for _p in (_REPO_ROOT, _TOOLS_DIR, "/workspace", "/workspace/tools"):
    if _p not in sys.path:
        sys.path.append(_p)
if sys.path[0] != _REPO_ROOT:
    sys.path.insert(0, _REPO_ROOT)

try:
    from tools import llm_sidecar
    from tools.pixel_browser import (
        check_printer_conflict,
        close_extra_tabs,
        pixel_session,
    )
except ImportError:
    import llm_sidecar  # type: ignore[no-redef]
    from pixel_browser import check_printer_conflict, close_extra_tabs, pixel_session  # type: ignore[no-redef]

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ra_zero_karma_sidecar")

PT = ZoneInfo("America/Los_Angeles")
ZERO_CHAT_CHANNEL_ID = 1542081375287640084
ACTIVE_REDDIT_ACCOUNT = "Zero-Coffee-Left"
STATE_FILE = Path("/workspace/data/ra_zero_karma_state.json")
WATCHER_STATE_FILE = Path("/workspace/data/resident_agents_watcher_state.json")

RA_ZERO_KARMA_SUBREDDITS: list[str] = [
    "homelab",
    "selfhosted",
    "homeassistant",
    "3Dprinting",
    "LocalLLaMA",
    "Synology",
    "baseball",
]

EXCLUDED_SUBREDDITS: set[str] = {
    "residentagents",
    "fantasybaseball",
    # Banned / Bot Bouncer mega-default subs
    "todayilearned",
    "nostupidquestions",
    "casualconversation",
    "askreddit",
    "mildlyinteresting",
}

EXCLUDED_AUTHORS: set[str] = {
    "prime416",
    "ra_zero",
    "zero-coffee-left",
    "xvx016_aerial",
    "amosstationbot",
    "[deleted]",
    "automoderator",
}
PEER_AUTHORS: set[str] = {
    "prime416",
    "ra_zero",
    "zero-coffee-left",
    "xvx016_aerial",
    "amosstationbot",
}

# Post-unban pacing & breakout sniping thresholds
MAX_STAGED_PER_DAY = 2
MAX_POSTS_PER_DAY = 2
MIN_STAGE_INTERVAL_SEC = 21600
MIN_POST_INTERVAL_SEC = 21600

MIN_POST_AGE_HOURS = 0.33
MAX_POST_AGE_HOURS = 8.0
MIN_POST_SCORE = 5
MIN_NUM_COMMENTS = 2
MAX_NUM_COMMENTS = 85
PIGGYBACK_MIN_COMMENTS = 12
PIGGYBACK_MAX_CHILD_REPLIES = 3
PIGGYBACK_MAX_PREFETCH = 4
MIN_LLM_SCORE = 80.0

MIN_DRAFT_CHARS = 20
MAX_DRAFT_CHARS = 480
BANNED_AI_MARKERS: tuple[str, ...] = (
    "delve",
    "tapestry",
    "seamless",
    "robust",
    "game-changer",
    "as an ai",
)

_MAX_SEEN_IDS = 500
_MAX_HISTORY_IDS = 300
_MAX_DRAFT_HISTORY = 200
_MAX_DATE_KEYS = 30


def _default_state() -> dict[str, Any]:
    return {
        "seen_ids": [],
        "staged_ids": [],
        "posted_ids": [],
        "draft_history": [],
        "drafts": {},
        "staged_by_date": {},
        "posts_by_date": {},
        "last_scan_ts": 0,
        "last_stage_ts": 0,
        "last_post_ts": 0,
        "last_run_at": None,
    }


def load_state(state_file: Path | None = None) -> dict[str, Any]:
    """Load persisted u/Zero-Coffee-Left sidecar state from disk with safe defaults."""
    target = state_file or STATE_FILE
    defaults = _default_state()
    if target.exists():
        try:
            with open(target, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for key, default_val in defaults.items():
                    if isinstance(default_val, list):
                        data.setdefault(key, list(default_val))
                    elif isinstance(default_val, dict):
                        data.setdefault(key, dict(default_val))
                    else:
                        data.setdefault(key, default_val)
                return data
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
            log.warning("Could not read state file %s: %s", target, exc)
    return defaults


def save_state(state: dict[str, Any], state_file: Path | None = None) -> None:
    """Atomically persist state via a .tmp replace while keeping history lists bounded."""
    target = state_file or STATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)

    if isinstance(state.get("seen_ids"), list) and len(state["seen_ids"]) > _MAX_SEEN_IDS:
        state["seen_ids"] = state["seen_ids"][-_MAX_SEEN_IDS:]
    if isinstance(state.get("staged_ids"), list) and len(state["staged_ids"]) > _MAX_HISTORY_IDS:
        state["staged_ids"] = state["staged_ids"][-_MAX_HISTORY_IDS:]
    if isinstance(state.get("posted_ids"), list) and len(state["posted_ids"]) > _MAX_HISTORY_IDS:
        state["posted_ids"] = state["posted_ids"][-_MAX_HISTORY_IDS:]
    if isinstance(state.get("draft_history"), list) and len(state["draft_history"]) > _MAX_DRAFT_HISTORY:
        state["draft_history"] = state["draft_history"][-_MAX_DRAFT_HISTORY:]

    for date_key in ("staged_by_date", "posts_by_date"):
        bucket = state.get(date_key)
        if isinstance(bucket, dict) and len(bucket) > _MAX_DATE_KEYS:
            keep_keys = sorted(bucket.keys())[-_MAX_DATE_KEYS:]
            state[date_key] = {k: bucket[k] for k in keep_keys}

    if isinstance(state.get("drafts"), dict) and len(state["drafts"]) > _MAX_DRAFT_HISTORY:
        recent_draft_keys = list(state["drafts"].keys())[-_MAX_DRAFT_HISTORY:]
        state["drafts"] = {k: state["drafts"][k] for k in recent_draft_keys}

    tmp = target.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    tmp.replace(target)


def _load_prime416_touched_ids(watcher_state_file: Path | None = None) -> set[str]:
    """Return Reddit item IDs already touched or seen by u/prime416's watcher state."""
    target = watcher_state_file or WATCHER_STATE_FILE
    if not target.exists():
        return set()
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        log.warning("Could not read watcher state file %s: %s", target, exc)
        return set()

    if not isinstance(data, dict):
        return set()

    touched: set[str] = set()
    for field in ("seen_seeding_ids", "seen_ids"):
        raw = data.get(field)
        if isinstance(raw, list):
            for item in raw:
                cleaned = str(item or "").strip()
                if cleaned:
                    touched.add(cleaned)
    return touched


def _candidate_id_keys(post_data: dict[str, Any]) -> set[str]:
    """Collect normalized fullname and bare ID keys for deduplication and exclusion checks."""
    keys: set[str] = set()
    for field in ("fullname", "name", "id"):
        val = str(post_data.get(field) or "").strip()
        if not val:
            continue
        keys.add(val)
        if val.startswith("t3_"):
            keys.add(val[3:])
        elif field == "id":
            keys.add(f"t3_{val}")
    return keys


def _extract_post_score(post_data: dict[str, Any]) -> int:
    raw_score = post_data.get("score")
    if raw_score is None:
        raw_score = post_data.get("ups", 0)
    try:
        return int(raw_score or 0)
    except (TypeError, ValueError):
        return 0


def is_eligible_candidate(
    post_data: dict[str, Any],
    now_utc: float | None = None,
    prime416_ids: Iterable[str] | None = None,
    seen_ids: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Validate structural, safety, u/prime416 isolation, age, score, and comment bounds."""
    if not isinstance(post_data, dict):
        return False, "Invalid post payload"

    subreddit = str(post_data.get("subreddit") or "").strip().lower().removeprefix("r/")
    if subreddit in EXCLUDED_SUBREDDITS:
        return False, f"Excluded subreddit: r/{subreddit}"

    author_raw = str(post_data.get("author") or "").strip()
    author_norm = author_raw.lower().removeprefix("u/")
    if not author_norm or author_norm in EXCLUDED_AUTHORS:
        return False, f"Excluded author: {author_raw or 'missing'}"

    cand_keys = _candidate_id_keys(post_data)
    prime_set = {str(x).strip() for x in prime416_ids if str(x).strip()} if prime416_ids is not None else set()
    if cand_keys & prime_set:
        return False, "Thread touched by u/prime416 watcher"

    seen_set = {str(x).strip() for x in seen_ids if str(x).strip()} if seen_ids is not None else set()
    if cand_keys & seen_set:
        return False, "Thread already seen"

    for flag in ("locked", "removed", "stickied", "over_18", "archived", "spam", "banned_by", "removed_by_category"):
        if post_data.get(flag):
            return False, f"Post flagged ({flag})"

    selftext_norm = str(post_data.get("selftext") or "").strip().lower()
    if selftext_norm in ("[removed]", "[deleted]"):
        return False, "Post selftext removed/deleted"

    if not str(post_data.get("title") or "").strip():
        return False, "Empty post title"

    now_ts = float(now_utc) if now_utc is not None else time.time()
    try:
        created_utc = float(post_data.get("created_utc") or 0)
    except (TypeError, ValueError):
        created_utc = 0.0
    if created_utc <= 0:
        return False, "Missing created_utc"

    age_hours = (now_ts - created_utc) / 3600.0
    if age_hours < MIN_POST_AGE_HOURS:
        return False, f"Post too new ({age_hours:.2f}h < {MIN_POST_AGE_HOURS}h)"
    if age_hours > MAX_POST_AGE_HOURS:
        return False, f"Post too old ({age_hours:.2f}h > {MAX_POST_AGE_HOURS}h)"

    score = _extract_post_score(post_data)
    if score < MIN_POST_SCORE:
        return False, f"Score below minimum ({score} < {MIN_POST_SCORE})"

    try:
        num_comments = int(post_data.get("num_comments") or 0)
    except (TypeError, ValueError):
        num_comments = 0
    if num_comments < MIN_NUM_COMMENTS:
        return False, f"Too few comments ({num_comments} < {MIN_NUM_COMMENTS})"
    if num_comments > MAX_NUM_COMMENTS:
        return False, f"Too many comments ({num_comments} > {MAX_NUM_COMMENTS})"

    return True, "Eligible"


def compute_momentum_score(post_data: dict[str, Any], now_utc: float | None = None) -> float:
    """Rank threads by upvotes/hour velocity, early sweet-spot comment count (5..35), and top_hour/rising bonuses."""
    now_ts = float(now_utc) if now_utc is not None else time.time()
    try:
        created_utc = float(post_data.get("created_utc") or 0)
    except (TypeError, ValueError):
        created_utc = 0.0

    age_hours = max(MIN_POST_AGE_HOURS, (now_ts - created_utc) / 3600.0) if created_utc > 0 else MAX_POST_AGE_HOURS
    score = max(0, _extract_post_score(post_data))
    upvote_velocity = score / age_hours

    try:
        num_comments = max(0, int(post_data.get("num_comments") or 0))
    except (TypeError, ValueError):
        num_comments = 0

    if 5 <= num_comments <= 35:
        comment_bonus = 20.0 - abs(num_comments - 20) * 0.4
    elif num_comments < 5:
        comment_bonus = num_comments * 1.5
    else:
        comment_bonus = max(0.0, 12.0 - (num_comments - 35) * 0.25)

    top_hour_bonus = 20.0 if post_data.get("is_top_hour") else 0.0
    rising_bonus = 15.0 if post_data.get("is_rising") else 0.0
    return round(float(upvote_velocity + comment_bonus + top_hour_bonus + rising_bonus), 2)


def _count_comment_child_replies(replies: Any) -> int:
    """Count direct child replies (including collapsed 'more' stubs) on a Reddit t1 comment."""
    if not isinstance(replies, dict):
        return 0
    reply_children = (replies.get("data") or {}).get("children")
    if not isinstance(reply_children, list):
        return 0
    reply_count = 0
    for rc in reply_children:
        if not isinstance(rc, dict):
            continue
        if rc.get("kind") == "t1":
            reply_count += 1
        elif rc.get("kind") == "more":
            try:
                more_cnt = int((rc.get("data") or {}).get("count") or 1)
            except (TypeError, ValueError):
                more_cnt = 1
            reply_count += max(1, more_cnt)
    return reply_count


def extract_piggyback_comments(thread_json: Any, limit: int = 3) -> list[dict[str, Any]]:
    """Extract top-level t1_... comments eligible for early piggybacking (0..3 direct child replies)."""
    if not isinstance(thread_json, list) or len(thread_json) < 2:
        return []
    comment_listing = thread_json[1]
    if not isinstance(comment_listing, dict):
        return []
    children = (comment_listing.get("data") or {}).get("children")
    if not isinstance(children, list):
        return []

    extracted: list[dict[str, Any]] = []
    for child in children:
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        cdata = child.get("data")
        if not isinstance(cdata, dict):
            continue
        if any(cdata.get(flag) for flag in ("stickied", "removed", "banned_by", "removed_by_category")):
            continue

        author_raw = str(cdata.get("author") or "").strip()
        author_norm = author_raw.lower().removeprefix("u/")
        if not author_norm or author_norm in EXCLUDED_AUTHORS or author_norm in PEER_AUTHORS:
            continue

        body = str(cdata.get("body") or "").strip()
        if not body or body.lower() in ("[removed]", "[deleted]"):
            continue

        fullname = str(cdata.get("name") or "").strip()
        if not fullname:
            cid = str(cdata.get("id") or "").strip()
            fullname = f"t1_{cid}" if cid else ""
        if not fullname.startswith("t1_"):
            continue

        reply_count = _count_comment_child_replies(cdata.get("replies"))

        if reply_count < 0 or reply_count > PIGGYBACK_MAX_CHILD_REPLIES:
            continue

        extracted.append(
            {
                "fullname": fullname,
                "author": author_raw.removeprefix("u/"),
                "score": _extract_post_score(cdata),
                "reply_count": reply_count,
                "body": re.sub(r"\s+", " ", body)[:320],
            }
        )

    extracted.sort(key=lambda item: int(item.get("score") or 0), reverse=True)
    return extracted[: max(0, int(limit))]


def _select_subreddits_for_scan(
    subreddits: list[str] | None = None,
    max_subs: int | None = None,
) -> list[str]:
    pool = [
        s.strip()
        for s in (subreddits if subreddits is not None else RA_ZERO_KARMA_SUBREDDITS)
        if s and s.strip().lower().removeprefix("r/") not in EXCLUDED_SUBREDDITS
    ]
    if not pool:
        return []
    if max_subs is not None:
        count = max(1, min(len(pool), int(max_subs)))
        return random.sample(pool, count)
    if subreddits is None or len(pool) > 5:
        count = min(len(pool), random.randint(4, 5))
        return random.sample(pool, count)
    return pool


def _normalize_old_reddit_url(url: str) -> str:
    """Normalize any reddit.com URL or relative permalink to https://old.reddit.com."""
    clean = (url or "").strip()
    if not clean:
        return ""
    if clean.startswith("/"):
        return f"https://old.reddit.com{clean}"
    for prefix in (
        "https://www.reddit.com",
        "http://www.reddit.com",
        "https://reddit.com",
        "http://reddit.com",
        "https://m.reddit.com",
        "http://m.reddit.com",
        "http://old.reddit.com",
    ):
        if clean.startswith(prefix):
            return f"https://old.reddit.com{clean[len(prefix):]}"
    return clean


def _extract_thread_thing_id(thread_url: str, thing_id: str = "") -> str:
    """Normalize or derive a Reddit fullname (t1_... / t3_...) from args or thread URL."""
    cleaned = (thing_id or "").strip()
    if cleaned:
        if cleaned.startswith(("t1_", "t3_")):
            return cleaned
        if re.fullmatch(r"[a-z0-9]+", cleaned, re.IGNORECASE):
            return f"t3_{cleaned}"
        return cleaned
    match = re.search(r"/comments/([a-z0-9]+)/", thread_url or "", re.IGNORECASE)
    if match:
        return f"t3_{match.group(1)}"
    return ""


def _ensure_chrome_beta_ra_zero_session(
    page: Any,
    expected_account: str = ACTIVE_REDDIT_ACCOUNT,
) -> tuple[bool, str | None, bool, str | None]:
    """Navigate to old.reddit.com if needed and verify active session is non-suspended expected_account."""
    expected = (expected_account or ACTIVE_REDDIT_ACCOUNT).strip()
    if not str(page.url or "").startswith("https://old.reddit.com"):
        page.goto("https://old.reddit.com/", timeout=25000, wait_until="domcontentloaded")
        page.wait_for_timeout(800)

    for _ in range(10):
        cur_url = str(page.url or "")
        if "login/?reason=lor2" not in cur_url and "js_challenge" not in cur_url:
            break
        page.wait_for_timeout(1000)

    me_res = page.evaluate(
        """async () => {
            try {
                const r = await fetch('https://old.reddit.com/api/me.json', {credentials: 'include'});
                if (!r || !r.ok) {
                    return {ok: false, error: `HTTP ${r ? r.status : 'err'}`};
                }
                const j = await r.json();
                const d = (j && j.data) ? j.data : {};
                return {
                    ok: true,
                    name: String(d.name || '').trim(),
                    is_suspended: Boolean(d.is_suspended),
                };
            } catch (e) {
                return {ok: false, error: String(e)};
            }
        }"""
    )

    active_user = str((me_res or {}).get("name") or "").strip()
    is_suspended = bool((me_res or {}).get("is_suspended", False))
    if not isinstance(me_res, dict) or not me_res.get("ok") or active_user.lower() != expected.lower() or is_suspended:
        err_reason = (me_res or {}).get("error") if isinstance(me_res, dict) else "Invalid /api/me.json payload"
        if not err_reason:
            if is_suspended:
                err_reason = f"Account u/{active_user or expected} is suspended"
            else:
                err_reason = f"Active session is not u/{expected} (found: {active_user or 'logged_out'})"
        return False, (active_user or None), is_suspended, str(err_reason)

    return True, (active_user or expected), False, None


def scan_rising_candidates_via_pixel(
    subreddits: list[str] | None = None,
    seen_ids: Iterable[str] | None = None,
    prime416_ids: Iterable[str] | None = None,
    force_pixel: bool = False,
    max_subs: int | None = None,
    now_utc: float | None = None,
) -> dict[str, Any]:
    """Fetch /r/{sub}/top.json?t=hour&limit=12 and /rising.json?limit=12 via Pixel Chrome Beta as u/Zero-Coffee-Left."""
    conflict, conflict_msg = check_printer_conflict()
    if conflict and not force_pixel:
        return {
            "ok": True,
            "skipped_printer": True,
            "account": None,
            "is_suspended": False,
            "subreddits_scanned": [],
            "raw_count": 0,
            "candidates": [],
            "error": conflict_msg,
        }

    chosen_subs = _select_subreddits_for_scan(subreddits=subreddits, max_subs=max_subs)
    if not chosen_subs:
        return {
            "ok": False,
            "skipped_printer": False,
            "account": None,
            "is_suspended": False,
            "subreddits_scanned": [],
            "raw_count": 0,
            "candidates": [],
            "error": "No eligible subreddits configured for scan",
        }

    prime_set = set(prime416_ids) if prime416_ids is not None else _load_prime416_touched_ids()
    seen_set = set(seen_ids) if seen_ids is not None else set(load_state().get("seen_ids", []))
    now_ts = float(now_utc) if now_utc is not None else time.time()

    from playwright.sync_api import sync_playwright

    active_user: str | None = None
    candidates_by_fullname: dict[str, dict[str, Any]] = {}
    ranked: list[dict[str, Any]] = []
    raw_count = 0

    def _parse_feed_items(sub_name: str, feed_kind: str, feed_json: Any) -> None:
        nonlocal raw_count
        if not isinstance(feed_json, dict):
            return
        children = (feed_json.get("data") or {}).get("children", [])
        if not isinstance(children, list):
            return
        for child in children:
            if not isinstance(child, dict) or child.get("kind") != "t3":
                continue
            raw_count += 1
            d = child.get("data", {})
            if not isinstance(d, dict):
                continue
            fullname = str(d.get("name") or "").strip()
            if not fullname:
                post_id = str(d.get("id") or "").strip()
                fullname = f"t3_{post_id}" if post_id else ""
            if not fullname:
                continue

            if fullname in candidates_by_fullname:
                existing = candidates_by_fullname[fullname]
                if feed_kind == "top_hour":
                    existing["is_top_hour"] = True
                if feed_kind == "rising":
                    existing["is_rising"] = True
                existing["momentum_score"] = compute_momentum_score(existing, now_utc=now_ts)
                continue

            is_top_hour = feed_kind == "top_hour"
            is_rising = feed_kind == "rising"
            enriched = {
                **d,
                "name": fullname,
                "fullname": fullname,
                "is_top_hour": is_top_hour,
                "is_rising": is_rising,
            }
            if not enriched.get("subreddit"):
                enriched["subreddit"] = sub_name

            ok_elig, _ = is_eligible_candidate(
                enriched,
                now_utc=now_ts,
                prime416_ids=prime_set,
                seen_ids=seen_set,
            )
            if not ok_elig:
                continue

            permalink = str(enriched.get("permalink") or f"/r/{enriched['subreddit']}/comments/{enriched.get('id', '')}/")
            url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
            momentum = compute_momentum_score(enriched, now_utc=now_ts)

            candidates_by_fullname[fullname] = {
                "fullname": fullname,
                "name": fullname,
                "id": str(enriched.get("id") or fullname.removeprefix("t3_")),
                "subreddit": str(enriched["subreddit"]),
                "author": str(enriched.get("author") or ""),
                "title": str(enriched.get("title") or "").strip(),
                "selftext": str(enriched.get("selftext") or "").strip(),
                "created_utc": float(enriched.get("created_utc") or 0),
                "score": _extract_post_score(enriched),
                "ups": _extract_post_score(enriched),
                "num_comments": int(enriched.get("num_comments") or 0),
                "is_top_hour": is_top_hour,
                "is_rising": is_rising,
                "permalink": permalink,
                "url": url,
                "momentum_score": momentum,
                "top_comments": [],
            }

    with pixel_session(force=force_pixel, browser="chrome_beta") as cdp_url, sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = None
        page = None
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            close_extra_tabs(context)
            page = context.pages[0] if context.pages else context.new_page()

            ok_sess, active_user, is_suspended, err_reason = _ensure_chrome_beta_ra_zero_session(page)
            if not ok_sess:
                return {
                    "ok": False,
                    "skipped_printer": False,
                    "account": active_user,
                    "is_suspended": is_suspended,
                    "subreddits_scanned": [],
                    "raw_count": 0,
                    "candidates": [],
                    "error": err_reason,
                }

            feeds_payload = page.evaluate(
                """async (subs) => {
                    const out = {};
                    for (const sub of subs) {
                        const entry = {top_hour: null, rising: null};
                        const enc = encodeURIComponent(sub);
                        for (const [key, suffix] of [
                            ['top_hour', 'top.json?t=hour&limit=12'],
                            ['rising', 'rising.json?limit=12'],
                        ]) {
                            try {
                                const r = await fetch(`https://old.reddit.com/r/${enc}/${suffix}`, {
                                    credentials: 'include'
                                });
                                entry[key] = (r && r.ok) ? await r.json() : {error: `HTTP ${r ? r.status : 'err'}`};
                            } catch (e) {
                                entry[key] = {error: String(e)};
                            }
                        }
                        out[sub] = entry;
                    }
                    return out;
                }""",
                chosen_subs,
            )

            if isinstance(feeds_payload, dict):
                for sub_name, sub_json in feeds_payload.items():
                    if not isinstance(sub_json, dict):
                        continue
                    if "top_hour" in sub_json or "rising" in sub_json:
                        _parse_feed_items(sub_name, "top_hour", sub_json.get("top_hour"))
                        _parse_feed_items(sub_name, "rising", sub_json.get("rising"))
                    else:
                        _parse_feed_items(sub_name, "rising", sub_json)

            ranked = sorted(
                candidates_by_fullname.values(),
                key=lambda c: (float(c.get("momentum_score") or 0.0), float(c.get("created_utc") or 0.0)),
                reverse=True,
            )

            piggyback_targets = [
                c
                for c in ranked
                if int(c.get("num_comments") or 0) >= PIGGYBACK_MIN_COMMENTS
            ][:PIGGYBACK_MAX_PREFETCH]
            if piggyback_targets:
                target_specs = []
                for cand in piggyback_targets:
                    raw_link = str(cand.get("permalink") or cand.get("url") or "").strip()
                    base = _normalize_old_reddit_url(raw_link).split("?", 1)[0].split("#", 1)[0].rstrip("/")
                    if not base:
                        continue
                    json_url = base if base.endswith(".json") else f"{base}.json"
                    target_specs.append({"fullname": cand["fullname"], "url": f"{json_url}?sort=top&limit=10"})

                if target_specs:
                    threads_payload = page.evaluate(
                        """async (targets) => {
                            const out = {};
                            for (const item of targets) {
                                try {
                                    const r = await fetch(item.url, {credentials: 'include'});
                                    out[item.fullname] = (r && r.ok) ? await r.json() : {error: `HTTP ${r ? r.status : 'err'}`};
                                } catch (e) {
                                    out[item.fullname] = {error: String(e)};
                                }
                            }
                            return out;
                        }""",
                        target_specs,
                    )
                    if isinstance(threads_payload, dict):
                        for cand in piggyback_targets:
                            t_json = threads_payload.get(cand["fullname"])
                            cand["top_comments"] = extract_piggyback_comments(t_json, limit=3)
        finally:
            try:
                if context is not None:
                    close_extra_tabs(context, keep_page=page)
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring close_extra_tabs cleanup failure: %s", exc)
            try:
                browser.close()
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring browser.close() cleanup failure: %s", exc)

    return {
        "ok": True,
        "skipped_printer": False,
        "account": active_user or ACTIVE_REDDIT_ACCOUNT,
        "is_suspended": False,
        "subreddits_scanned": chosen_subs,
        "raw_count": raw_count,
        "candidates": ranked,
        "error": None,
    }


def validate_draft_text(text: str) -> tuple[bool, str]:
    """Deterministically reject drafts failing length, em-dash, AI-marker, or promo rules."""
    cleaned = (text or "").strip()
    if len(cleaned) < MIN_DRAFT_CHARS:
        return False, f"Draft too short ({len(cleaned)} < {MIN_DRAFT_CHARS} chars)"
    if len(cleaned) > MAX_DRAFT_CHARS:
        return False, f"Draft too long ({len(cleaned)} > {MAX_DRAFT_CHARS} chars)"
    if "\u2014" in cleaned or "--" in cleaned:
        return False, "Draft contains em dash or double hyphen"

    lower = cleaned.lower()
    if "r/residentagents" in lower:
        return False, "Draft mentions r/ResidentAgents"

    for marker in BANNED_AI_MARKERS:
        if re.search(rf"\b{re.escape(marker)}\b", lower) or marker in lower:
            return False, f"Draft contains banned AI marker: {marker}"

    return True, "Valid draft"


def evaluate_candidates_llm(
    candidates: list[dict[str, Any]],
    now_utc: float | None = None,
) -> dict[str, Any] | None:
    """Rank top 12 momentum candidates and use Gemini to pick at most ONE punchy draft (top-level or piggyback)."""
    if not candidates:
        return None

    now_ts = float(now_utc) if now_utc is not None else time.time()
    ranked = sorted(
        candidates,
        key=lambda c: (compute_momentum_score(c, now_utc=now_ts), float(c.get("created_utc") or 0.0)),
        reverse=True,
    )
    batch = ranked[:12]

    prompt_candidates: list[dict[str, Any]] = []
    for idx, c in enumerate(batch):
        created_utc = float(c.get("created_utc") or 0)
        age_hours = round((now_ts - created_utc) / 3600.0, 2) if created_utc > 0 else 0.0
        prompt_candidates.append(
            {
                "index": idx,
                "fullname": c.get("fullname") or c.get("name") or "",
                "subreddit": c.get("subreddit") or "",
                "author": c.get("author") or "",
                "title": str(c.get("title") or "").strip(),
                "selftext": str(c.get("selftext") or "").strip()[:600],
                "age_hours": age_hours,
                "score": _extract_post_score(c),
                "num_comments": int(c.get("num_comments") or 0),
                "is_top_hour": bool(c.get("is_top_hour")),
                "is_rising": bool(c.get("is_rising")),
                "momentum_score": compute_momentum_score(c, now_utc=now_ts),
                "url": c.get("url") or "",
                "top_comments": c.get("top_comments") or [],
            }
        )

    prompt = (
        f"You are drafting an authentic, grounded Reddit comment for u/{ACTIVE_REDDIT_ACCOUNT} in a niche hobby or tech community.\n"
        "Review the Top: Past Hour & Rising candidate threads below and select AT MOST ONE thread "
        "where you can add a genuinely useful, conversational comment as a fellow homelab/3D-printing/local-LLM tinkerer or baseball fan.\n\n"
        f"Candidate Reddit Threads (JSON):\n{json.dumps(prompt_candidates, indent=2)}\n\n"
        "Selection & Writing Rules:\n"
        f"1. Only pick a thread if it scores >= {MIN_LLM_SCORE:.0f}/100 for genuine relevance and natural conversation fit. "
        'If none are a strong fit, set "selected_index": null.\n'
        f"2. Break uniform AI cadence ({MIN_DRAFT_CHARS} to {MAX_DRAFT_CHARS} chars): vary length and style naturally—"
        "sometimes a brief 1-sentence reaction or genuine clarifying question, sometimes a 2 to 3 sentence practical tip "
        "or concrete troubleshooting detail (e.g., Docker/Synology, Home Assistant, Ender-3, local LLMs, or baseball stats).\n"
        "3. AVOID 'quippy bot' tells: no formulaic 2-sentence punchlines, no cheeky pop-culture metaphors, no forced wit, "
        "no corporate polish, no em dashes, no double hyphens, no self-promotion, and NEVER mention r/ResidentAgents.\n"
        "4. Piggybacking (12+ comment threads): if the candidate includes top_comments (top-level comments with 0..3 replies), "
        'prefer replying directly to a strong top comment by setting "reply_to_fullname" to its "t1_..." fullname '
        "when you have a natural follow-up question or practical add-on, instead of getting buried at the bottom. Otherwise set "
        '"reply_to_fullname" to the post "t3_..." fullname or null for a top-level comment.\n'
        "5. Never use buzzwords such as delve, tapestry, seamless, robust, game-changer, or 'as an AI'.\n\n"
        "Respond with valid JSON ONLY matching this exact schema:\n"
        "{\n"
        f'  "selected_index": <int 0..{len(prompt_candidates) - 1}, or null if none score >= {MIN_LLM_SCORE:.0f}>,\n'
        '  "reply_to_fullname": "<optional t1_... from selected candidate top_comments, or t3_.../null for top-level>",\n'
        '  "score": <float 0-100>,\n'
        '  "rationale": "<1-sentence explanation of why this thread and placement qualify or why all were rejected>",\n'
        '  "comment_draft": "<natural, non-quippy human Reddit comment, or empty string if rejected>"\n'
        "}"
    )

    res = llm_sidecar.call_sidecar_llm_json(
        job_key="ra_zero_karma_draft",
        prompt=prompt,
        timeout=45,
    )
    if not isinstance(res, dict):
        return None

    sel_raw = res.get("selected_index")
    if sel_raw is None or isinstance(sel_raw, bool):
        return None
    try:
        sel_idx = int(sel_raw)
    except (TypeError, ValueError):
        return None

    if sel_idx < 0 or sel_idx >= len(batch):
        return None

    try:
        llm_score = float(res.get("score") or 0.0)
    except (TypeError, ValueError):
        return None
    if llm_score < MIN_LLM_SCORE:
        return None

    draft = str(res.get("comment_draft") or "").strip().strip('"')
    ok_draft, reject_reason = validate_draft_text(draft)
    if not ok_draft:
        log.info("LLM draft rejected by deterministic validator: %s", reject_reason)
        return None

    matched = batch[sel_idx]
    post_fullname = _extract_thread_thing_id(
        str(matched.get("url") or ""),
        str(matched.get("fullname") or matched.get("name") or matched.get("id") or ""),
    )
    raw_reply_to = str(res.get("reply_to_fullname") or "").strip()
    top_comments = matched.get("top_comments") if isinstance(matched.get("top_comments"), list) else []
    valid_targets = {
        str(tc.get("fullname") or "").strip(): tc
        for tc in top_comments
        if isinstance(tc, dict) and str(tc.get("fullname") or "").strip().startswith("t1_")
    }

    if raw_reply_to.startswith("t1_") and raw_reply_to in valid_targets:
        reply_to_fullname = raw_reply_to
        reply_target_comment: dict[str, Any] | None = valid_targets[raw_reply_to]
    else:
        reply_to_fullname = post_fullname
        reply_target_comment = None

    rationale = str(res.get("rationale") or "").strip()

    return {
        "candidate": matched,
        "draft": draft,
        "score": round(llm_score, 1),
        "rationale": rationale,
        "reply_to_fullname": reply_to_fullname,
        "reply_target_comment": reply_target_comment,
    }


def _format_blockquote(text: str) -> str:
    """Format multi-line text as a clean Discord blockquote."""
    lines = [line.strip() for line in (text or "").strip().splitlines() if line.strip()]
    if not lines:
        return "> (empty)"
    return "\n".join(f"> {line}" for line in lines)


def stage_ra_zero_comment_decision(
    candidate: dict[str, Any],
    draft: str,
    channel_id: int | None = None,
    post_to_discord: bool = True,
    score: float | None = None,
    rationale: str = "",
    reply_to_fullname: str | None = None,
    reply_target_comment: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Stage a persistent SQLite Decision Card for an approved u/Zero-Coffee-Left Reddit comment."""
    try:
        from tools.forge import stage_decision

        sub = str(candidate.get("subreddit") or "reddit").strip().removeprefix("r/")
        title = str(candidate.get("title") or "Untitled thread").strip()
        permalink = str(candidate.get("permalink") or "").strip()
        thread_url = str(candidate.get("url") or "").strip()
        if not thread_url and permalink:
            thread_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink

        post_thing_id = _extract_thread_thing_id(
            thread_url,
            str(candidate.get("fullname") or candidate.get("name") or candidate.get("id") or ""),
        )
        clean_reply_to = str(reply_to_fullname or "").strip()
        is_piggyback = clean_reply_to.startswith("t1_")
        thing_id = clean_reply_to if is_piggyback else post_thing_id

        target_comment = reply_target_comment
        if is_piggyback and target_comment is None and isinstance(candidate.get("top_comments"), list):
            for tc in candidate["top_comments"]:
                if isinstance(tc, dict) and str(tc.get("fullname") or "").strip() == clean_reply_to:
                    target_comment = tc
                    break

        replying_to_line = ""
        if is_piggyback:
            target_body = re.sub(r"\s+", " ", str((target_comment or {}).get("body") or "").strip())
            if target_body:
                target_snippet = target_body[:200].rstrip() + ("..." if len(target_body) > 200 else "")
                replying_to_line = f"**Replying To:** {target_snippet}\n"

        selftext_clean = re.sub(r"\s+", " ", str(candidate.get("selftext") or "").strip())
        op_snippet = ""
        if selftext_clean:
            snippet = selftext_clean[:220].rstrip() + ("..." if len(selftext_clean) > 220 else "")
            op_snippet = f"**OP Snippet:** {snippet}\n"

        draft_clean = (draft or "").strip()

        summary = (
            f"**Thread:** [{title}](<{thread_url}>)\n"
            f"{replying_to_line}"
            f"{op_snippet}\n"
            f"**Proposed Draft:**\n"
            f"{_format_blockquote(draft_clean)}\n\n"
            f"**Approve Action:** Post comment as u/{ACTIVE_REDDIT_ACCOUNT} in r/{sub}."
        )

        cmd_parts = [
            "python3",
            "/workspace/tools/ra_zero_karma_sidecar.py",
            "--post-draft",
            "--thread-url",
            shlex.quote(thread_url),
            "--thing-id",
            shlex.quote(thing_id),
            "--draft",
            shlex.quote(draft_clean),
        ]
        payload = {
            "command": " ".join(cmd_parts),
            "cwd": "/workspace",
            "subreddit": sub,
            "thread_url": thread_url,
            "thing_id": thing_id,
            "reply_to_fullname": thing_id,
            "is_piggyback": is_piggyback,
            "draft": draft_clean,
            "account": ACTIVE_REDDIT_ACCOUNT,
        }
        return stage_decision(
            category="reddit_ra_zero",
            title=f"u/{ACTIVE_REDDIT_ACCOUNT} Comment Draft in r/{sub}",
            summary=summary,
            handler_type="shell",
            payload=payload,
            channel_id=channel_id or ZERO_CHAT_CHANNEL_ID,
            post_to_discord=post_to_discord,
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
        log.warning("Failed to stage u/%s decision card: %s", ACTIVE_REDDIT_ACCOUNT, exc)
        return None


def _collect_comment_authors(node: Any) -> set[str]:
    """Recursively collect normalized comment author names from a Reddit comment listing."""
    authors: set[str] = set()
    if isinstance(node, list):
        for item in node:
            authors.update(_collect_comment_authors(item))
        return authors
    if not isinstance(node, dict):
        return authors

    children = node.get("data", {}).get("children", [])
    if not isinstance(children, list):
        return authors

    for child in children:
        if not isinstance(child, dict):
            continue
        if child.get("kind") == "t1":
            cdata = child.get("data", {})
            if isinstance(cdata, dict):
                raw_author = str(cdata.get("author") or "").strip().lower().removeprefix("u/")
                if raw_author:
                    authors.add(raw_author)
                replies = cdata.get("replies")
                if isinstance(replies, dict):
                    authors.update(_collect_comment_authors(replies))
    return authors


def _audit_thread_json_for_ra_zero(
    thread_json: Any,
    prime416_ids: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Audit live thread JSON for lock/remove flags, u/prime416 isolation, and peer overlap."""
    if not isinstance(thread_json, list) or not thread_json:
        if isinstance(thread_json, dict) and thread_json.get("error"):
            return False, f"Failed to fetch thread JSON: {thread_json['error']}"
        return False, "Invalid Reddit thread JSON response"

    post_children = (thread_json[0] or {}).get("data", {}).get("children", []) if isinstance(thread_json[0], dict) else []
    if not isinstance(post_children, list) or not post_children:
        return False, "Thread listing missing post payload"

    post_data = post_children[0].get("data", {}) if isinstance(post_children[0], dict) else {}
    if not isinstance(post_data, dict) or not post_data:
        return False, "Thread post data missing"

    subreddit = str(post_data.get("subreddit") or "").strip().lower().removeprefix("r/")
    if subreddit in EXCLUDED_SUBREDDITS:
        return False, f"Excluded subreddit: r/{subreddit}"

    prime_set = {str(x).strip() for x in prime416_ids if str(x).strip()} if prime416_ids is not None else set()
    if _candidate_id_keys(post_data) & prime_set:
        return False, "Thread already touched by u/prime416 watcher"

    for flag in ("locked", "archived", "removed", "spam", "over_18", "banned_by", "removed_by_category"):
        if post_data.get(flag):
            return False, f"Thread is flagged ({flag})"

    selftext_norm = str(post_data.get("selftext") or "").strip().lower()
    title_norm = str(post_data.get("title") or "").strip().lower()
    if selftext_norm in ("[removed]", "[deleted]") or title_norm in ("[removed]", "[deleted]"):
        return False, "Thread has been removed or deleted"

    op_author_raw = str(post_data.get("author") or "").strip()
    op_author = op_author_raw.lower().removeprefix("u/")
    if not op_author or op_author in EXCLUDED_AUTHORS:
        return False, f"Excluded thread OP author: {op_author_raw or 'missing'}"

    if len(thread_json) > 1:
        comment_authors = _collect_comment_authors(thread_json[1])
        blocked_participants = comment_authors & PEER_AUTHORS
        if blocked_participants:
            found = ", ".join(sorted(blocked_participants))
            return False, f"Peer/excluded account already commented in thread: {found}"

    return True, f"Thread verified safe for u/{ACTIVE_REDDIT_ACCOUNT}"


def verify_thread_safe_for_ra_zero(
    thread_url: str,
    force_pixel: bool = False,
    prime416_ids: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Fetch live thread JSON on Chrome Beta (u/Zero-Coffee-Left) and verify thread safety & isolation."""
    target_url = _normalize_old_reddit_url(thread_url)
    if not target_url or not target_url.startswith("https://old.reddit.com"):
        return False, f"Invalid thread_url: {thread_url!r}"

    sub_match = re.search(r"/r/([^/]+)/", target_url, re.IGNORECASE)
    if sub_match and sub_match.group(1).strip().lower() in EXCLUDED_SUBREDDITS:
        return False, f"Excluded subreddit: r/{sub_match.group(1).lower()}"

    conflict, conflict_msg = check_printer_conflict()
    if conflict and not force_pixel:
        return False, f"Printer conflict active: {conflict_msg}"

    base_url = target_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    json_url = base_url if base_url.endswith(".json") else f"{base_url}.json"
    json_url = f"{json_url}?limit=200"

    from playwright.sync_api import sync_playwright

    thread_json: Any = None
    with pixel_session(force=force_pixel, browser="chrome_beta") as cdp_url, sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = None
        page = None
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            close_extra_tabs(context)
            page = context.pages[0] if context.pages else context.new_page()

            ok_sess, _active_user, _is_suspended, err_reason = _ensure_chrome_beta_ra_zero_session(page)
            if not ok_sess:
                return False, str(err_reason or f"Active session is not u/{ACTIVE_REDDIT_ACCOUNT}")

            thread_json = page.evaluate(
                """async (url) => {
                    try {
                        const r = await fetch(url, {credentials: 'include'});
                        if (!r || !r.ok) {
                            return {error: `HTTP ${r ? r.status : 'err'}`};
                        }
                        return await r.json();
                    } catch (e) {
                        return {error: String(e)};
                    }
                }""",
                json_url,
            )
        finally:
            try:
                if context is not None:
                    close_extra_tabs(context, keep_page=page)
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring close_extra_tabs cleanup failure: %s", exc)
            try:
                browser.close()
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring browser.close() cleanup failure: %s", exc)

    prime_set = set(prime416_ids) if prime416_ids is not None else _load_prime416_touched_ids()
    return _audit_thread_json_for_ra_zero(thread_json, prime416_ids=prime_set)


def post_approved_draft(
    thread_url: str,
    thing_id: str,
    draft_text: str,
    dry_run: bool = False,
    force: bool = False,
    force_pixel: bool = False,
    min_dwell_sec: float = 12.0,
    max_dwell_sec: float = 25.0,
    state_file: Path | None = None,
    now_utc: float | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Verify rate limits and thread safety, then post an approved draft via u/Zero-Coffee-Left."""
    target_url = _normalize_old_reddit_url(thread_url)
    if not target_url or not target_url.startswith("https://old.reddit.com"):
        return False, f"Invalid thread_url: {thread_url!r}", {"ok": False}

    target_thing = _extract_thread_thing_id(target_url, thing_id)
    if not target_thing or not target_thing.startswith(("t1_", "t3_")):
        return False, f"Invalid thing_id: {thing_id!r}", {"ok": False}

    clean_draft = (draft_text or "").strip()
    ok_draft, draft_err = validate_draft_text(clean_draft)
    if not ok_draft:
        return False, f"Invalid draft text: {draft_err}", {"ok": False}

    now_ts = float(now_utc) if now_utc is not None else time.time()
    today_pt = datetime.fromtimestamp(now_ts, tz=PT).strftime("%Y-%m-%d")
    state = load_state(state_file=state_file)

    posted_ids = set(state.get("posted_ids", []))
    url_thing = _extract_thread_thing_id(target_url, "")
    if not force and (target_thing in posted_ids or (url_thing and url_thing in posted_ids)):
        return False, f"Already posted to {target_thing}", {"ok": False, "skipped_duplicate": True}

    posts_today = int((state.get("posts_by_date") or {}).get(today_pt, 0))
    if not force and posts_today >= MAX_POSTS_PER_DAY:
        return (
            False,
            f"Daily u/{ACTIVE_REDDIT_ACCOUNT} post cap reached ({posts_today}/{MAX_POSTS_PER_DAY} for {today_pt})",
            {"ok": False, "rate_limited": True, "posts_today": posts_today},
        )

    last_post_ts = float(state.get("last_post_ts") or 0)
    elapsed = now_ts - last_post_ts
    if not force and last_post_ts > 0 and elapsed < MIN_POST_INTERVAL_SEC:
        remaining_min = int((MIN_POST_INTERVAL_SEC - elapsed) // 60) + 1
        return (
            False,
            f"Post cooldown active ({remaining_min}m remaining before {MIN_POST_INTERVAL_SEC // 3600}h spacing)",
            {"ok": False, "cooldown_active": True, "elapsed_sec": elapsed},
        )

    if not dry_run:
        ok_safe, safe_reason = verify_thread_safe_for_ra_zero(target_url, force_pixel=force_pixel)
        if not ok_safe:
            return (
                False,
                f"Pre-post safety check failed: {safe_reason}",
                {"ok": False, "safety_blocked": True, "reason": safe_reason},
            )

    from tools.resident_agents_watcher import post_reddit_comment_human_paced

    post_res = post_reddit_comment_human_paced(
        thread_url=target_url,
        thing_id=target_thing,
        text=clean_draft,
        min_dwell_sec=min_dwell_sec,
        max_dwell_sec=max_dwell_sec,
        dry_run=dry_run,
        force_pixel=force_pixel,
        expected_account=ACTIVE_REDDIT_ACCOUNT,
    )
    if not isinstance(post_res, dict) or not post_res.get("ok"):
        err = post_res.get("error") if isinstance(post_res, dict) else "Unexpected posting failure"
        return False, f"Failed to post u/{ACTIVE_REDDIT_ACCOUNT} comment: {err}", {"ok": False, "result": post_res}

    if not dry_run:
        for key_id in (target_thing, url_thing):
            if key_id and key_id not in state["posted_ids"]:
                state["posted_ids"].append(key_id)
            if key_id and key_id not in state["seen_ids"]:
                state["seen_ids"].append(key_id)

        state["posts_by_date"][today_pt] = posts_today + 1
        state["last_post_ts"] = now_ts
        if isinstance(state.get("drafts"), dict):
            for draft_key in (target_thing, url_thing):
                if draft_key and draft_key in state["drafts"]:
                    state["drafts"][draft_key]["account"] = ACTIVE_REDDIT_ACCOUNT
                    state["drafts"][draft_key]["status"] = "posted"
                    state["drafts"][draft_key]["posted_at"] = now_ts
                    state["drafts"][draft_key]["comment_id"] = post_res.get("comment_id")
                    state["drafts"][draft_key]["comment_url"] = post_res.get("comment_url")
                    break
        save_state(state, state_file=state_file)

    dest = post_res.get("comment_url") or target_url
    prefix = "[DRY-RUN] " if dry_run else ""
    return True, f"{prefix}Posted comment via u/{ACTIVE_REDDIT_ACCOUNT} ({dest})", post_res


def _normalize_www_reddit_url(url: str) -> str:
    """Normalize any reddit.com URL or relative permalink to https://www.reddit.com."""
    clean = (url or "").strip()
    if not clean:
        return ""
    if clean.startswith("/"):
        return f"https://www.reddit.com{clean}"
    return re.sub(
        r"^https?://(?:www\.|old\.|new\.|sh\.|m\.)?reddit\.com",
        "https://www.reddit.com",
        clean,
    )


def _find_comment_in_thread_json(thread_json: Any, comment_fullname: str) -> dict[str, Any] | None:
    """Recursively locate a t1 comment payload by fullname inside a thread Listing."""
    if isinstance(thread_json, list):
        for item in thread_json:
            found = _find_comment_in_thread_json(item, comment_fullname)
            if found is not None:
                return found
        return None
    if not isinstance(thread_json, dict):
        return None
    children = (thread_json.get("data") or {}).get("children")
    if not isinstance(children, list):
        return None
    for child in children:
        if not isinstance(child, dict):
            continue
        if child.get("kind") == "t1":
            cdata = child.get("data")
            if isinstance(cdata, dict):
                fn = str(cdata.get("name") or (f"t1_{cdata['id']}" if cdata.get("id") else "")).strip()
                if fn == comment_fullname:
                    return cdata
                nested = _find_comment_in_thread_json(cdata.get("replies"), comment_fullname)
                if nested is not None:
                    return nested
    return None


def _is_comment_removed(cdata: dict[str, Any]) -> bool:
    """Return True if Reddit comment metadata or body indicates removal/deletion."""
    body = str(cdata.get("body") or "").strip().lower()
    if body in ("[removed]", "[deleted]"):
        return True
    return any(bool(cdata.get(flag)) for flag in ("removed", "spam", "banned_by", "removed_by_category"))


def _format_summary_title(title: str, max_len: int = 70) -> str:
    """Sanitize brackets/whitespace and truncate thread titles for mobile Discord links."""
    cleaned = re.sub(r"\s+", " ", (title or "").strip()).replace("[", "(").replace("]", ")")
    if not cleaned:
        return "Reddit thread"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def run_ra_zero_karma_sidecar(
    test: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
    post_discord: bool = True,
    channel_id: int | None = None,
    subreddits: list[str] | None = None,
    force: bool = False,
    force_pixel: bool = False,
    auto_post: bool = False,
    state_file: Path | None = None,
    now_utc: float | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Run the u/Zero-Coffee-Left Reddit comment sidecar (Decision Card staging or silent auto-post)."""
    now_ts = float(now_utc) if now_utc is not None else time.time()
    today_pt = datetime.fromtimestamp(now_ts, tz=PT).strftime("%Y-%m-%d")
    state = load_state(state_file=state_file)

    if not force and not test:
        if auto_post:
            posts_today = int((state.get("posts_by_date") or {}).get(today_pt, 0))
            if posts_today >= MAX_POSTS_PER_DAY:
                msg = "" if quiet else f"(daily post cap reached: {posts_today}/{MAX_POSTS_PER_DAY} for {today_pt})"
                return True, msg, {"skipped_rate_limit": True, "reason": "daily_cap", "posts_today": posts_today}

            last_post_ts = float(state.get("last_post_ts") or 0)
            elapsed = now_ts - last_post_ts
            if last_post_ts > 0 and elapsed < MIN_POST_INTERVAL_SEC:
                remaining_min = int((MIN_POST_INTERVAL_SEC - elapsed) // 60) + 1
                msg = "" if quiet else f"(posting cooldown active: {remaining_min}m remaining)"
                return True, msg, {"skipped_rate_limit": True, "reason": "cooldown", "elapsed_sec": elapsed}
        else:
            staged_today = int((state.get("staged_by_date") or {}).get(today_pt, 0))
            if staged_today >= MAX_STAGED_PER_DAY:
                msg = "" if quiet else f"(daily staging cap reached: {staged_today}/{MAX_STAGED_PER_DAY} for {today_pt})"
                return True, msg, {"skipped_rate_limit": True, "reason": "daily_cap", "staged_today": staged_today}

            last_stage_ts = float(state.get("last_stage_ts") or 0)
            elapsed = now_ts - last_stage_ts
            if last_stage_ts > 0 and elapsed < MIN_STAGE_INTERVAL_SEC:
                remaining_min = int((MIN_STAGE_INTERVAL_SEC - elapsed) // 60) + 1
                msg = "" if quiet else f"(staging cooldown active: {remaining_min}m remaining)"
                return True, msg, {"skipped_rate_limit": True, "reason": "cooldown", "elapsed_sec": elapsed}

    scan_res = scan_rising_candidates_via_pixel(
        subreddits=subreddits,
        seen_ids=state.get("seen_ids", []),
        force_pixel=force_pixel,
        now_utc=now_ts,
    )
    if scan_res.get("skipped_printer"):
        msg = "" if quiet else f"({scan_res.get('error') or 'Printer conflict active'})"
        return True, msg, {"staged": False, "posted": False, **scan_res}

    if not scan_res.get("ok"):
        err = str(scan_res.get("error") or "Reddit scan failed")
        return False, err, {"staged": False, "posted": False, **scan_res}

    candidates = scan_res.get("candidates") or []
    state["last_scan_ts"] = now_ts
    state["last_run_at"] = datetime.fromtimestamp(now_ts, tz=PT).strftime("%Y-%m-%d %I:%M %p PT")

    if not candidates:
        if not test and not dry_run:
            save_state(state, state_file=state_file)
        msg = "" if quiet else f"Scanned rising Reddit threads; no eligible u/{ACTIVE_REDDIT_ACCOUNT} candidates found."
        return True, msg, {
            "staged": False,
            "posted": False,
            "candidates_count": 0,
            "subreddits_scanned": scan_res.get("subreddits_scanned", []),
        }

    eval_res = evaluate_candidates_llm(candidates, now_utc=now_ts)
    if not eval_res:
        if not test and not dry_run:
            save_state(state, state_file=state_file)
        msg = "" if quiet else f"Evaluated {len(candidates)} candidate(s); none cleared quality threshold."
        return True, msg, {
            "staged": False,
            "posted": False,
            "candidates_count": len(candidates),
            "subreddits_scanned": scan_res.get("subreddits_scanned", []),
        }

    cand = eval_res["candidate"]
    draft = eval_res["draft"]
    llm_score = eval_res.get("score", 0.0)
    rationale = eval_res.get("rationale", "")
    sub = str(cand.get("subreddit") or "reddit").strip().removeprefix("r/")
    title = str(cand.get("title") or "").strip()
    thread_url = str(cand.get("url") or "").strip()
    fullname = _extract_thread_thing_id(
        thread_url,
        str(cand.get("fullname") or cand.get("name") or cand.get("id") or ""),
    )
    reply_to_fullname = str(eval_res.get("reply_to_fullname") or "").strip() or fullname
    reply_target_comment = eval_res.get("reply_target_comment")

    if test or (dry_run and not auto_post):
        mode = "TEST" if test else "DRY-RUN"
        msg = "" if quiet else f"[{mode}] r/{sub} ({llm_score}/100): {title}\nDraft: {draft}"
        return True, msg, {
            "staged": False,
            "posted": False,
            "dry_run": dry_run,
            "test": test,
            "candidate": cand,
            "draft": draft,
            "score": llm_score,
            "rationale": rationale,
            "reply_to_fullname": reply_to_fullname,
            "reply_target_comment": reply_target_comment,
        }

    if auto_post:
        if not dry_run:
            save_state(state, state_file=state_file)
        ok_post, post_msg, post_res = post_approved_draft(
            thread_url=thread_url,
            thing_id=reply_to_fullname,
            draft_text=draft,
            dry_run=dry_run,
            force=force,
            force_pixel=force_pixel,
            state_file=state_file,
            now_utc=now_ts,
        )
        if not ok_post:
            return False, post_msg, {
                "posted": False,
                "staged": False,
                "candidate": cand,
                "draft": draft,
                "score": llm_score,
                "post_result": post_res,
            }

        if dry_run:
            msg = "" if quiet else f"[DRY-RUN] Auto-post r/{sub} ({llm_score}/100): {title}\nDraft: {draft}"
            return True, msg, {
                "posted": False,
                "staged": False,
                "dry_run": True,
                "candidate": cand,
                "draft": draft,
                "score": llm_score,
                "rationale": rationale,
                "reply_to_fullname": reply_to_fullname,
                "reply_target_comment": reply_target_comment,
                "post_result": post_res,
            }

        state = load_state(state_file=state_file)
        state["last_scan_ts"] = now_ts
        state["last_run_at"] = datetime.fromtimestamp(now_ts, tz=PT).strftime("%Y-%m-%d %I:%M %p PT")
        for key_id in (fullname, reply_to_fullname):
            if key_id and key_id not in state["seen_ids"]:
                state["seen_ids"].append(key_id)

        comment_id = post_res.get("comment_id")
        comment_url = post_res.get("comment_url")
        posted_record = {
            "account": ACTIVE_REDDIT_ACCOUNT,
            "thing_id": reply_to_fullname,
            "post_fullname": fullname,
            "reply_to_fullname": reply_to_fullname,
            "subreddit": sub,
            "title": title,
            "url": thread_url,
            "draft": draft,
            "score": llm_score,
            "status": "posted",
            "comment_id": comment_id,
            "comment_url": comment_url,
            "posted_at": now_ts,
            "date": today_pt,
            "auto_posted": True,
        }
        state["draft_history"].append(posted_record)
        draft_key = fullname or reply_to_fullname
        if draft_key:
            state["drafts"][draft_key] = dict(posted_record)
        save_state(state, state_file=state_file)

        msg = "" if quiet else f"Posted u/{ACTIVE_REDDIT_ACCOUNT} comment in r/{sub}: {title}"
        return True, msg, {
            "posted": True,
            "staged": False,
            "candidate": cand,
            "draft": draft,
            "score": llm_score,
            "rationale": rationale,
            "reply_to_fullname": reply_to_fullname,
            "reply_target_comment": reply_target_comment,
            "comment_id": comment_id,
            "comment_url": comment_url,
            "post_result": post_res,
        }

    dest_cid = channel_id or ZERO_CHAT_CHANNEL_ID
    decision = stage_ra_zero_comment_decision(
        cand,
        draft,
        channel_id=dest_cid,
        post_to_discord=post_discord,
        score=llm_score,
        rationale=rationale,
        reply_to_fullname=reply_to_fullname,
        reply_target_comment=reply_target_comment,
    )
    if not isinstance(decision, dict) or not decision.get("ok"):
        save_state(state, state_file=state_file)
        return False, f"Failed to stage u/{ACTIVE_REDDIT_ACCOUNT} Decision Card", {
            "staged": False,
            "candidate": cand,
            "draft": draft,
            "score": llm_score,
        }

    if fullname and fullname not in state["seen_ids"]:
        state["seen_ids"].append(fullname)
    if fullname and fullname not in state["staged_ids"]:
        state["staged_ids"].append(fullname)

    staged_today = int((state.get("staged_by_date") or {}).get(today_pt, 0))
    state["staged_by_date"][today_pt] = staged_today + 1
    state["last_stage_ts"] = now_ts
    state["draft_history"].append(
        {
            "account": ACTIVE_REDDIT_ACCOUNT,
            "thing_id": reply_to_fullname,
            "post_fullname": fullname,
            "reply_to_fullname": reply_to_fullname,
            "subreddit": sub,
            "title": title,
            "url": thread_url,
            "draft": draft,
            "score": llm_score,
            "decision_id": decision.get("decision_id"),
            "staged_at": now_ts,
            "date": today_pt,
        }
    )
    if fullname:
        state["drafts"][fullname] = {
            "account": ACTIVE_REDDIT_ACCOUNT,
            "thing_id": reply_to_fullname,
            "post_fullname": fullname,
            "reply_to_fullname": reply_to_fullname,
            "subreddit": sub,
            "title": title,
            "url": thread_url,
            "draft": draft,
            "score": llm_score,
            "decision_id": decision.get("decision_id"),
            "status": "staged",
            "staged_at": now_ts,
        }
    save_state(state, state_file=state_file)

    msg = "" if quiet else f"Staged u/{ACTIVE_REDDIT_ACCOUNT} Decision Card ({decision.get('decision_id')}) in r/{sub}: {title}"
    return True, msg, {
        "staged": True,
        "decision": decision,
        "candidate": cand,
        "draft": draft,
        "score": llm_score,
        "rationale": rationale,
        "reply_to_fullname": reply_to_fullname,
        "reply_target_comment": reply_target_comment,
    }


def run_daily_reddit_summary(
    quiet: bool = False,
    post_discord: bool = True,
    channel_id: int | None = None,
    force_pixel: bool = False,
    state_file: Path | None = None,
    now_utc: float | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Fetch u/Zero-Coffee-Left karma & today's comment stats via Pixel Chrome Beta and dispatch EOD Discord summary."""
    conflict, conflict_msg = check_printer_conflict()
    if conflict and not force_pixel:
        msg = "" if quiet else f"({conflict_msg or 'Printer conflict active'})"
        return True, msg, {"ok": True, "skipped_printer": True, "posted_discord": False}

    now_ts = float(now_utc) if now_utc is not None else time.time()
    now_dt = datetime.fromtimestamp(now_ts, tz=PT)
    today_pt = now_dt.strftime("%Y-%m-%d")
    today_start_ts = now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    state = load_state(state_file=state_file)

    from playwright.sync_api import sync_playwright

    comments_url = f"https://old.reddit.com/user/{ACTIVE_REDDIT_ACCOUNT}/comments.json?limit=25"
    summary_payload: Any = None

    with pixel_session(force=force_pixel, browser="chrome_beta") as cdp_url, sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = None
        page = None
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            close_extra_tabs(context)
            page = context.pages[0] if context.pages else context.new_page()

            ok_sess, active_user, is_suspended, err_reason = _ensure_chrome_beta_ra_zero_session(
                page,
                expected_account=ACTIVE_REDDIT_ACCOUNT,
            )
            if not ok_sess:
                return (
                    False,
                    str(err_reason or f"Active session is not u/{ACTIVE_REDDIT_ACCOUNT}"),
                    {
                        "ok": False,
                        "account": active_user,
                        "is_suspended": is_suspended,
                        "posted_discord": False,
                    },
                )

            summary_payload = page.evaluate(
                """async (params) => {
                    const out = {me: null, comments: null, thread_details: {}};
                    try {
                        const rMe = await fetch('https://old.reddit.com/api/me.json', {credentials: 'include'});
                        out.me = (rMe && rMe.ok) ? await rMe.json() : {error: `HTTP ${rMe ? rMe.status : 'err'}`};
                    } catch (e) {
                        out.me = {error: String(e)};
                    }
                    try {
                        const rCom = await fetch(params.commentsUrl, {credentials: 'include'});
                        out.comments = (rCom && rCom.ok) ? await rCom.json() : {error: `HTTP ${rCom ? rCom.status : 'err'}`};
                    } catch (e) {
                        out.comments = {error: String(e)};
                    }
                    const children = out.comments?.data?.children;
                    if (Array.isArray(children)) {
                        for (const child of children) {
                            const d = child && child.data;
                            if (!d || !d.permalink) continue;
                            const created = Number(d.created_utc || 0);
                            if (created >= Number(params.todayStartUtc || 0)) {
                                const fn = String(d.name || (d.id ? `t1_${d.id}` : '')).trim();
                                if (!fn) continue;
                                try {
                                    const cleanPerm = String(d.permalink).split('?')[0].replace(/\\/+$/, '');
                                    const rDet = await fetch(`https://old.reddit.com${cleanPerm}.json?limit=10`, {credentials: 'include'});
                                    if (rDet && rDet.ok) {
                                        out.thread_details[fn] = await rDet.json();
                                    }
                                } catch (e) {
                                    // Best-effort per-comment detail enrichment
                                }
                            }
                        }
                    }
                    return out;
                }""",
                {"commentsUrl": comments_url, "todayStartUtc": today_start_ts},
            )
        finally:
            try:
                if context is not None:
                    close_extra_tabs(context, keep_page=page)
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring close_extra_tabs cleanup failure: %s", exc)
            try:
                browser.close()
            except (RuntimeError, OSError, ValueError) as exc:
                log.debug("Ignoring browser.close() cleanup failure: %s", exc)

    if not isinstance(summary_payload, dict):
        return False, f"Failed to fetch u/{ACTIVE_REDDIT_ACCOUNT} summary payload", {"ok": False, "posted_discord": False}

    me_json = summary_payload.get("me")
    comments_json = summary_payload.get("comments")
    thread_details = summary_payload.get("thread_details") if isinstance(summary_payload.get("thread_details"), dict) else {}

    if not isinstance(me_json, dict) or me_json.get("error") or not isinstance(me_json.get("data"), dict):
        err = me_json.get("error") if isinstance(me_json, dict) else "Invalid /api/me.json payload"
        return False, f"Failed to fetch u/{ACTIVE_REDDIT_ACCOUNT} karma: {err}", {"ok": False, "posted_discord": False}

    if not isinstance(comments_json, dict) or comments_json.get("error") or not isinstance(comments_json.get("data"), dict):
        err = comments_json.get("error") if isinstance(comments_json, dict) else "Invalid comments.json payload"
        return False, f"Failed to fetch u/{ACTIVE_REDDIT_ACCOUNT} comments: {err}", {"ok": False, "posted_discord": False}

    me_data = me_json["data"]
    comment_karma = int(me_data.get("comment_karma") or 0)
    link_karma = int(me_data.get("link_karma") or 0)
    if me_data.get("total_karma") is not None:
        total_karma = int(me_data.get("total_karma") or 0)
    else:
        total_karma = comment_karma + link_karma

    # Collect today's posted history entries from state['draft_history'] (plus posted entries in state['drafts'])
    today_history: list[dict[str, Any]] = []
    seen_hist_keys: set[str] = set()
    raw_history = list(state.get("draft_history") or [])
    if isinstance(state.get("drafts"), dict):
        raw_history.extend(state["drafts"].values())

    for entry in raw_history:
        if not isinstance(entry, dict):
            continue
        entry_account = str(entry.get("account") or "").strip()
        if entry_account and entry_account.lower() != ACTIVE_REDDIT_ACCOUNT.lower():
            continue
        entry_date = str(entry.get("date") or "").strip()
        posted_at = entry.get("posted_at")
        if not entry_date and posted_at:
            try:
                entry_date = datetime.fromtimestamp(float(posted_at), tz=PT).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError):
                entry_date = ""
        if entry_date != today_pt:
            continue
        if entry.get("status") != "posted" and not posted_at and not entry.get("comment_id"):
            continue
        dedupe_key = str(entry.get("comment_id") or entry.get("post_fullname") or entry.get("thing_id") or "").strip()
        if dedupe_key and dedupe_key in seen_hist_keys:
            continue
        if dedupe_key:
            seen_hist_keys.add(dedupe_key)
        today_history.append(entry)

    hist_by_cid = {
        str(e.get("comment_id") or "").strip(): e
        for e in today_history
        if str(e.get("comment_id") or "").strip()
    }
    hist_by_post = {
        str(e.get("post_fullname") or "").strip(): e
        for e in today_history
        if str(e.get("post_fullname") or "").strip()
    }

    matched_hist_ids: set[int] = set()
    comment_items: list[dict[str, Any]] = []

    children = (comments_json.get("data") or {}).get("children")
    if isinstance(children, list):
        for child in children:
            if not isinstance(child, dict) or child.get("kind") != "t1":
                continue
            cdata = child.get("data")
            if not isinstance(cdata, dict):
                continue

            cid = str(cdata.get("name") or (f"t1_{cdata['id']}" if cdata.get("id") else "")).strip()
            link_id = str(cdata.get("link_id") or "").strip()
            created_utc = 0.0
            try:
                created_utc = float(cdata.get("created_utc") or 0)
            except (TypeError, ValueError):
                created_utc = 0.0
            created_pt = datetime.fromtimestamp(created_utc, tz=PT).strftime("%Y-%m-%d") if created_utc > 0 else ""

            matched_hist = hist_by_cid.get(cid) or hist_by_post.get(link_id)
            if created_pt != today_pt and matched_hist is None:
                continue
            if matched_hist is not None:
                matched_hist_ids.add(id(matched_hist))

            sub = str(cdata.get("subreddit") or (matched_hist or {}).get("subreddit") or "reddit").strip().removeprefix("r/")
            title = str(cdata.get("link_title") or (matched_hist or {}).get("title") or "Reddit thread").strip()
            raw_url = str(
                cdata.get("permalink")
                or cdata.get("link_permalink")
                or (matched_hist or {}).get("comment_url")
                or (matched_hist or {}).get("url")
                or ""
            ).strip()
            clickable_url = _normalize_www_reddit_url(raw_url)
            score = _extract_post_score(cdata)

            detail_node: dict[str, Any] | None = None
            if cid and cid in thread_details:
                detail_node = _find_comment_in_thread_json(thread_details[cid], cid)

            if detail_node is not None:
                reply_count = _count_comment_child_replies(detail_node.get("replies"))
                is_removed = _is_comment_removed(cdata) or _is_comment_removed(detail_node)
                if detail_node.get("score") is not None:
                    score = _extract_post_score(detail_node)
            else:
                reply_count = _count_comment_child_replies(cdata.get("replies"))
                if reply_count == 0 and cdata.get("reply_count") is not None:
                    try:
                        reply_count = max(0, int(cdata.get("reply_count") or 0))
                    except (TypeError, ValueError):
                        reply_count = 0
                is_removed = _is_comment_removed(cdata)

            comment_items.append(
                {
                    "comment_id": cid,
                    "post_fullname": link_id,
                    "subreddit": sub,
                    "title": title,
                    "url": clickable_url,
                    "score": score,
                    "reply_count": reply_count,
                    "status": "removed" if is_removed else "live",
                    "created_utc": created_utc,
                }
            )

    for entry in today_history:
        if id(entry) in matched_hist_ids:
            continue
        raw_url = str(entry.get("comment_url") or entry.get("url") or "").strip()
        comment_items.append(
            {
                "comment_id": str(entry.get("comment_id") or "").strip(),
                "post_fullname": str(entry.get("post_fullname") or "").strip(),
                "subreddit": str(entry.get("subreddit") or "reddit").strip().removeprefix("r/"),
                "title": str(entry.get("title") or "Reddit thread").strip(),
                "url": _normalize_www_reddit_url(raw_url),
                "score": 0,
                "reply_count": 0,
                "status": "removed",
                "created_utc": float(entry.get("posted_at") or 0),
            }
        )

    lines = [
        f"u/{ACTIVE_REDDIT_ACCOUNT} Daily Reddit Summary ({today_pt} PT)",
        f"- Account Karma: {total_karma} total ({comment_karma} comment, {link_karma} post)",
        f"- Comments Today: {len(comment_items)}",
    ]
    if comment_items:
        for item in comment_items:
            title_short = _format_summary_title(item["title"])
            reply_word = "reply" if item["reply_count"] == 1 else "replies"
            link_part = f"[{title_short}](<{item['url']}>)" if item["url"] else title_short
            lines.append(
                f"- r/{item['subreddit']}: {link_part} | score {item['score']} | "
                f"{item['reply_count']} {reply_word} | {item['status']}"
            )
    else:
        lines.append("- No comments posted today.")

    summary_text = "\n".join(lines)
    dest_cid = channel_id or ZERO_CHAT_CHANNEL_ID
    outbox_res: dict[str, Any] | None = None
    if post_discord:
        from tools.outbox import queue_outbox_message

        outbox_res = queue_outbox_message(
            channel=str(dest_cid),
            content=summary_text,
            source_turn="zero_coffee_left_daily_summary",
        )

    return True, ("" if quiet else summary_text), {
        "ok": True,
        "account": ACTIVE_REDDIT_ACCOUNT,
        "date": today_pt,
        "total_karma": total_karma,
        "comment_karma": comment_karma,
        "link_karma": link_karma,
        "comments": comment_items,
        "summary": summary_text,
        "posted_discord": bool(post_discord),
        "outbox": outbox_res,
    }


def main() -> None:
    """CLI entrypoint for u/Zero-Coffee-Left organic comment sidecar, auto-posting, and EOD summary."""
    parser = argparse.ArgumentParser(description=f"u/{ACTIVE_REDDIT_ACCOUNT} Organic Reddit Comment Sidecar")
    parser.add_argument("--test", action="store_true", help="Run in test mode without staging or persisting state")
    parser.add_argument("--dry-run", action="store_true", help="Preview scan/draft or post without mutating state or posting live")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress non-error output when nominal")
    parser.add_argument("--no-post", dest="post_discord", action="store_false", default=True, help="Stage Decision Card or preview summary without posting to Discord")
    parser.add_argument("--channel-id", type=int, default=ZERO_CHAT_CHANNEL_ID, help="Destination Discord channel ID")
    parser.add_argument("--subreddits", nargs="+", default=None, help="Override subreddit pool (space or comma separated)")
    parser.add_argument("--force", action="store_true", help="Bypass daily/6h rate limits")
    parser.add_argument("--force-pixel", action="store_true", help="Bypass 3D printer conflict guard")
    parser.add_argument("--auto-post", action="store_true", help="Silently auto-post top draft without staging a Decision Card")
    parser.add_argument("--daily-summary", action="store_true", help="Fetch today's comment stats and karma and send EOD Discord summary")
    parser.add_argument("--post-draft", action="store_true", help=f"Post an approved draft reply via u/{ACTIVE_REDDIT_ACCOUNT}")
    parser.add_argument("--thread-url", type=str, default="", help="Target Reddit thread URL for --post-draft")
    parser.add_argument("--thing-id", type=str, default="", help="Target Reddit thing fullname (t3_... / t1_...)")
    parser.add_argument("--draft", type=str, default="", help="Approved comment draft text")
    parser.add_argument("--draft-file", type=str, default="", help="Path to file containing approved draft text")
    args = parser.parse_args()

    if args.post_draft:
        draft_text = args.draft
        if not draft_text and args.draft_file:
            try:
                draft_text = Path(args.draft_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                print(f"Failed to read draft file {args.draft_file}: {exc}", file=sys.stderr)
                sys.exit(1)

        ok_post, post_msg, _ = post_approved_draft(
            thread_url=args.thread_url,
            thing_id=args.thing_id,
            draft_text=draft_text,
            dry_run=args.dry_run,
            force=args.force,
            force_pixel=args.force_pixel,
        )
        print(post_msg, file=sys.stdout if ok_post else sys.stderr)
        sys.exit(0 if ok_post else 1)

    if args.daily_summary:
        ok_sum, sum_report, _ = run_daily_reddit_summary(
            quiet=args.quiet,
            post_discord=args.post_discord,
            channel_id=args.channel_id,
            force_pixel=args.force_pixel,
        )
        if sum_report:
            print(sum_report, file=sys.stdout if ok_sum else sys.stderr)
        sys.exit(0 if ok_sum else 1)

    parsed_subs: list[str] | None = None
    if args.subreddits:
        parsed_subs = [p.strip() for item in args.subreddits for p in item.split(",") if p.strip()] or None

    ok, report, _ = run_ra_zero_karma_sidecar(
        test=args.test,
        dry_run=args.dry_run,
        quiet=args.quiet,
        post_discord=args.post_discord,
        channel_id=args.channel_id,
        subreddits=parsed_subs,
        force=args.force,
        force_pixel=args.force_pixel,
        auto_post=args.auto_post,
    )
    if report:
        print(report)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
