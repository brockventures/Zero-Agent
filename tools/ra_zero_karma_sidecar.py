"""Organic Reddit Comment Draft Sidecar for u/RA_Zero (Chunk 1: Discovery, Filters & LLM Drafter).

Scans rising threads in helpful-answer subreddits via Pixel 8 Pro Chrome Beta CDP,
applies strict safety/eligibility filters and separation from u/prime416, ranks
candidates by momentum, and drafts high-signal comments with Gemini.

Enforces zero automated voting and strict account isolation from u/prime416.
"""

from __future__ import annotations

import json
import logging
import random
import re
import sys
import time
from collections.abc import Iterable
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
STATE_FILE = Path("/workspace/data/ra_zero_karma_state.json")
WATCHER_STATE_FILE = Path("/workspace/data/resident_agents_watcher_state.json")

RA_ZERO_KARMA_SUBREDDITS: list[str] = [
    "explainlikeimfive",
    "NoStupidQuestions",
    "todayilearned",
    "docker",
    "linux",
    "Python",
    "HomeNetworking",
    "LifeProTips",
]

EXCLUDED_SUBREDDITS: set[str] = {"residentagents", "fantasybaseball"}

EXCLUDED_AUTHORS: set[str] = {
    "prime416",
    "ra_zero",
    "xvx016_aerial",
    "amosstationbot",
    "[deleted]",
    "automoderator",
}

# Post-unban pacing & eligibility thresholds
MAX_STAGED_PER_DAY = 2
MAX_POSTS_PER_DAY = 2
MIN_STAGE_INTERVAL_SEC = 21600
MIN_POST_INTERVAL_SEC = 21600

MIN_POST_AGE_HOURS = 0.42
MAX_POST_AGE_HOURS = 6.0
MIN_POST_SCORE = 10
MIN_NUM_COMMENTS = 3
MAX_NUM_COMMENTS = 80
MIN_LLM_SCORE = 80.0

MIN_DRAFT_CHARS = 30
MAX_DRAFT_CHARS = 700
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
    """Load persisted u/RA_Zero sidecar state from disk with safe defaults."""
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
    """Rank threads by upvotes/hour velocity, sweet-spot comment count (5..45), and rising bonus."""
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

    if 5 <= num_comments <= 45:
        comment_bonus = 20.0 - abs(num_comments - 25) * 0.4
    elif num_comments < 5:
        comment_bonus = num_comments * 1.5
    else:
        comment_bonus = max(0.0, 10.0 - (num_comments - 45) * 0.25)

    rising_bonus = 15.0 if post_data.get("is_rising") else 0.0
    return round(float(upvote_velocity + comment_bonus + rising_bonus), 2)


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


def scan_rising_candidates_via_pixel(
    subreddits: list[str] | None = None,
    seen_ids: Iterable[str] | None = None,
    prime416_ids: Iterable[str] | None = None,
    force_pixel: bool = False,
    max_subs: int | None = None,
    now_utc: float | None = None,
) -> dict[str, Any]:
    """Fetch /r/{sub}/rising.json?limit=12 via Pixel 8 Pro Chrome Beta as u/RA_Zero."""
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

    me_res: dict[str, Any] = {}
    feeds_payload: dict[str, Any] = {}

    with pixel_session(force=force_pixel, browser="chrome_beta") as cdp_url, sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(cdp_url)
        context = None
        page = None
        try:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            close_extra_tabs(context)
            page = context.pages[0] if context.pages else context.new_page()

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
            if not isinstance(me_res, dict) or not me_res.get("ok") or active_user.lower() != "ra_zero" or is_suspended:
                err_reason = (me_res or {}).get("error") if isinstance(me_res, dict) else "Invalid /api/me.json payload"
                if not err_reason:
                    if is_suspended:
                        err_reason = f"Account u/{active_user or 'RA_Zero'} is suspended"
                    else:
                        err_reason = f"Active session is not u/RA_Zero (found: {active_user or 'logged_out'})"
                return {
                    "ok": False,
                    "skipped_printer": False,
                    "account": active_user or None,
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
                        try {
                            const r = await fetch(`https://old.reddit.com/r/${encodeURIComponent(sub)}/rising.json?limit=12`, {
                                credentials: 'include'
                            });
                            out[sub] = (r && r.ok) ? await r.json() : {error: `HTTP ${r ? r.status : 'err'}`};
                        } catch (e) {
                            out[sub] = {error: String(e)};
                        }
                    }
                    return out;
                }""",
                chosen_subs,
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

    candidates_by_fullname: dict[str, dict[str, Any]] = {}
    raw_count = 0

    if isinstance(feeds_payload, dict):
        for sub_name, sub_json in feeds_payload.items():
            if not isinstance(sub_json, dict):
                continue
            children = sub_json.get("data", {}).get("children", [])
            if not isinstance(children, list):
                continue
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
                if not fullname or fullname in candidates_by_fullname:
                    continue

                enriched = {**d, "name": fullname, "fullname": fullname, "is_rising": True}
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
                    "is_rising": True,
                    "permalink": permalink,
                    "url": url,
                    "momentum_score": momentum,
                }

    ranked = sorted(
        candidates_by_fullname.values(),
        key=lambda c: (float(c.get("momentum_score") or 0.0), float(c.get("created_utc") or 0.0)),
        reverse=True,
    )

    return {
        "ok": True,
        "skipped_printer": False,
        "account": str(me_res.get("name") or "RA_Zero"),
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
    """Rank top 12 momentum candidates and use Gemini to pick at most ONE high-signal draft."""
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
                "momentum_score": compute_momentum_score(c, now_utc=now_ts),
                "url": c.get("url") or "",
            }
        )

    prompt = (
        "You are drafting an authentic, genuinely helpful Reddit comment for u/RA_Zero.\n"
        "Review the top rising candidate threads below and select AT MOST ONE thread where you can "
        "leave a concrete, high-signal answer or practical insight.\n\n"
        f"Candidate Reddit Threads (JSON):\n{json.dumps(prompt_candidates, indent=2)}\n\n"
        "Selection & Writing Rules:\n"
        f"1. Only pick a thread if it scores >= {MIN_LLM_SCORE:.0f}/100 for helpfulness and clarity. "
        'If none are a strong fit, set "selected_index": null.\n'
        "2. Write a concrete, helpful 2 to 4 sentence human Reddit comment (30 to 700 chars) that directly "
        "addresses the OP's question or topic with specific practical detail.\n"
        "3. Sound like a real person typing on Reddit: no AI clichés, no corporate polish, no em dashes, "
        "no double hyphens, no self-promotion, and NEVER mention r/ResidentAgents.\n"
        "4. Never use buzzwords such as delve, tapestry, seamless, robust, game-changer, or 'as an AI'.\n\n"
        "Respond with valid JSON ONLY matching this exact schema:\n"
        "{\n"
        f'  "selected_index": <int 0..{len(prompt_candidates) - 1}, or null if none score >= {MIN_LLM_SCORE:.0f}>,\n'
        '  "score": <float 0-100>,\n'
        '  "rationale": "<1-sentence explanation of why this thread qualifies or why all were rejected>",\n'
        '  "comment_draft": "<2-4 sentence helpful human comment, or empty string if rejected>"\n'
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
    rationale = str(res.get("rationale") or "").strip()

    return {
        "candidate": matched,
        "draft": draft,
        "score": round(llm_score, 1),
        "rationale": rationale,
    }
