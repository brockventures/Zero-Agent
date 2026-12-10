"""Singleton polling/routing daemon and quiet-hours delivery gate for BRIEF."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

_BRIEF_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BRIEF_DIR.parents[1]


def _is_same_dir(entry: str, target_dir: Path) -> bool:
    try:
        return Path(entry or ".").resolve() == target_dir
    except OSError:
        return False


# Strip tools/brief from sys.path so tools/brief/queue.py never shadows stdlib queue
# when daemon.py is invoked as a script path (python3 .../tools/brief/daemon.py).
sys.path[:] = [p for p in sys.path if not _is_same_dir(p, _BRIEF_DIR)]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.brief.config import (
    DEFAULT_SECRETS_PATH,
    DEFAULT_STATE_DIR,
    VALID_RUNTIME_MODES,
    BriefConfig,
    _normalize_email,
    ensure_memory_scaffold,
    is_kill_switch_active,
    touch_heartbeat,
    write_outbox_spool_atomic,
)

if TYPE_CHECKING:
    from tools.brief.gate import BriefApprovalGate
from tools.brief.harness import DryRunHarness
from tools.brief.queue import BriefQueue
from tools.brief.router import BriefRouter
from tools.brief.timer_runner import (
    build_morning_inbox_sweep_cards,
    enqueue_birthday_reminder,
    enqueue_core_friends_reconnect,
    enqueue_daily_review,
    enqueue_dated_reminders,
    enqueue_evening_radar,
    enqueue_marketing_sweep,
    enqueue_morning_brief,
    enqueue_morning_inbox_sweep,
    enqueue_social_last_seen_review,
    enqueue_weekly_proactive_digest,
    extract_newsletter_summary_bullets,
    format_newsletter_card_description,
    resolve_newsletter_max_bullets,
)
from tools.brief.watchdog import (
    _DISCORD_API_BASE,
    _DISCORD_USER_AGENT,
    _atomic_write_json,
    _format_pt_timestamp,
    _resolve_discord_bot_token,
    _wrap_urls_in_angles,
    dispatch_brief_discord_message,
    run_watchdog,
)
from tools.brief.watchers import CalendarWatcher, CursorStore, GmailWatcher
from tools.daemon_singleton import (
    acquire_singleton_lock,
    find_live_daemon_pids,
    is_lock_held,
    release_singleton_lock,
)

logger = logging.getLogger(__name__)

_PROCESS_BOOT_TIME: float = time.time()
BRIEF_RELOAD_REQUESTS_FILENAME = "brief_reload_requests.json"
_VALID_BRIEF_RELOAD_MODES: tuple[str, ...] = ("gate", "reader", "all")
_BRIEF_AUTO_RELOAD_MAX_AGE_SECONDS: float = 600.0
_BRIEF_AUTO_RELOAD_CB_LIMIT: int = 3
_BRIEF_AUTO_RELOAD_CB_WINDOW_SECONDS: float = 180.0
_BRIEF_AUTO_RELOAD_APPLIED_MAX: int = 64

_MAX_DISCORD_CHARS = 1950
_WATCHDOG_INTERVAL_SECONDS = 900.0
_MAX_ROUTER_DRAIN_PER_TICK = 50
_MORNING_BRIEF_HOUR_PT = 7
_DAILY_REVIEW_HOUR_PT = 18
_EVENING_RADAR_HOUR_PT = 18
_NO_GATE_STORE = object()

ZERO_BOT_USER_ID = 1542285964213358633
BRIEF_ZERO_ESCALATION_PREFIX = "📡 **[BRIEF Escalation to Zero]:**"
_ESCALATE_ZERO_LINE_RE = re.compile(
    r"^(?:\*{0,2})(?:ESCALATE_ZERO|ESCALATE_TO_ZERO|\[ESCALATE_ZERO\]|\[ESCALATE_TO_ZERO\])(?:\*{0,2})\s*:?\s*(.*)$",
    re.IGNORECASE,
)
_HANDOFF_FENCE_RE = re.compile(
    r"```(?:handoff|json)?\s*\n?(\{[\s\S]*?\})\s*```",
    re.IGNORECASE,
)
_BRIEF_PROTOCOL_MARKER = "[ZERO ESCALATION PROTOCOL"
_BRIEF_REACT_ONLY_RE = re.compile(
    r"^\s*\[\s*REACT\s*:\s*([^\]]+?)\s*\]\s*$",
    re.IGNORECASE,
)
_DISCORD_CHANNEL_ID_LINE_RE = re.compile(
    r"^\[DISCORD_CHANNEL_ID\]:\s*(\d+)\s*$",
    re.MULTILINE,
)
_DISCORD_MESSAGE_ID_LINE_RE = re.compile(
    r"^\[DISCORD_MESSAGE_ID\]:\s*([A-Za-z0-9_-]+)\s*$",
    re.MULTILINE,
)
_DISCORD_MSG_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_BRIEF_DISCORD_INTERACTIVE_GUIDANCE = """## Interactive `#brief` Completion Reactions (`[REACT: ✅]`) & Batch Task Rescheduling
- When handling a straightforward routine `#brief` action (archiving email(s), creating a calendar event or reminder, rescheduling task(s), or completing a forwarded Next-Step button) that succeeds cleanly with no errors, partial failures, or clarifying follow-up questions needed, reply with ONLY `[REACT: ✅]` (nothing else) so BRIEF adds a `✅` reaction directly to the originating message or card instead of posting a redundant `'Done'` embed.
- Whenever there is an error, partial failure, ambiguity, or clarifying question needed (or when the owner asks a question expecting information or details), post a normal concise text reply.
- For Next-Step button clicks carrying `[OWNER_CONFIRM_TOKEN]`, the token is single-use: when rescheduling 2+ tasks (e.g., `"Reschedule overdue to weekend"`), emit ONE `tasks.reschedule_batch` proposal (`args: {"tasks": [{"task_id": ...}, ...], "due": "YYYY-MM-DD"}`) carrying the `owner_confirm_token` instead of looping `tasks.reschedule` one by one."""

BRIEF_EMBED_COLORS: dict[str, int] = {
    "Urgent": 0xEF4444,
    "Morning Brief": 0xD4A017,
    "Deliveries": 0x14B8A6,
    "School & Family": 0xF59E0B,
    "Tasks & Radar": 0xF97316,
    "Inbox": 0x8B5CF6,
    "BRIEF": 0x3B82F6,
}

_TIME_ATOM = (
    r"(?:(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:[ap]\.?m\.?)"
    r"|(?:[01]?\d|2[0-3]):[0-5]\d(?:\s*(?:[ap]\.?m\.?))?)"
)
_BACKTICK_TIME_INNER_RE = re.compile(
    rf"^\s*({_TIME_ATOM}(?:\s*[-–—]\s*{_TIME_ATOM})?)(?:\s+(?:PT|PST|PDT))?\s*$",
    re.IGNORECASE,
)
_BACKTICK_OR_FENCE_RE = re.compile(r"```[\s\S]*?```|(?<!`)`([^`\n]+)`(?!`)")
_MD_HEADING_LINE_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$")
_STANDALONE_BOLD_LINE_RE = re.compile(r"^\*\*([^*]+(?:\*(?!\*)[^*]+)*)\*\*$")
_BRIEF_CHOICES_TRAILING_RE = re.compile(
    r"\[\s*CHOICES\s*:\s*([^\]]*)\]\s*$",
    re.IGNORECASE,
)
_MAX_BRIEF_NEXT_STEP_BUTTONS = 5
_MAX_DISCORD_BUTTON_LABEL_CHARS = 80
_UNSUPPORTED_BRIEF_NEXT_STEP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Sending / forwarding email or messages directly (only drafting is allowed)
    re.compile(
        r"^(?:send|email|mail|forward|fwd|text|sms|dm|slack|tweet)\b"
        r"(?!\s+(?:summary|note|digest)\s+to\s+brief\b)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:send|forward)\s+(?:an?\s+|the\s+|this\s+)?(?:email|reply|response|message|mail|thread|sms|text|now|it|directly)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:reply|approve)\s*(?:&|and)\s*send\b",
        re.IGNORECASE,
    ),
    # Deleting / trashing / canceling events / RSVPing directly
    re.compile(
        r"^(?:delete|trash|erase|purge|rsvp|unsubscribe)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:delete|trash|erase|permanently\s+remove)\s+(?:an?\s+|the\s+|this\s+|all\s+)?(?:email|thread|message|event|meeting|calendar|task|item)s?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bcancel\s+(?:the\s+|this\s+)?(?:event|meeting|appointment|invite|calendar)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:accept|decline|confirm)\s+(?:the\s+|this\s+)?(?:invite|rsvp|meeting|calendar\s+invite)\b",
        re.IGNORECASE,
    ),
    # Purchases, orders, payments, bookings, phone calls
    re.compile(
        r"^(?:buy|purchase|pay|checkout|venmo|zelle|donate|subscribe|call|phone|dial)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:place\s+(?:an?\s+)?order|order\s+(?:now|online|groceries|food|delivery|replacement|from\b|on\b))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:make|place|submit)\s+(?:a\s+|an\s+)?(?:purchase|payment|order|phone\s+call|call)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:buy|purchase|pay\s+for)\s+(?:now|this|it|tickets?|gifts?|online)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bbook\s+(?:a\s+|the\s+)?(?:flight|hotel|table|reservation|ride|uber|lyft|trip|tickets?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bclick\s+unsubscribe\b", re.IGNORECASE),
)
_DELIVERY_SIGNAL_RE = re.compile(
    r"(?<![-\w])(?:"
    r"shipping|shipped|delivery|delivered|out for delivery|amazon|ups|fedex|usps|dhl|ontrac"
    r"|package|parcel|shipment|tracking\s+(?:number|#|link|info|id)"
    r"|your\s+order|order\s+(?:confirmed|placed|shipped|delivered|#\d+)"
    r")(?![-\w])",
    re.IGNORECASE,
)
_SCHOOL_FAMILY_RE = re.compile(
    r"(?<![-\w])(?:"
    r"konstella|famly|rcsdk8|school|pto|pta|classroom|dismissal|preschool|elementary|daycare|family"
    r")(?![-\w])",
    re.IGNORECASE,
)

_IGNORE_PREFIX_RE = re.compile(
    r"^(?:\*{0,2})(?:IGNORED?|\[NO_REPLY\]|NO_REPLY)(?:\*{0,2})(?:[:\s\-!.(]|$)",
    re.IGNORECASE,
)
_VERDICT_IGNORE_RE = re.compile(
    r"^(?:\*{0,2})(?:VERDICT|OUTCOME|DECISION|ACTION)\s*(?:\*{0,2}\s*:\s*\*{0,2}|:\s*\*{0,2})\s*(?:IGNORE|\[?NO_REPLY\]?)\b",
    re.IGNORECASE,
)
_SILENT_PHRASE_RE = re.compile(
    r"\b(?:staying|stay|remaining|remain|kept|keeping|stays)\s+(?:completely\s+)?silent\b|\bsilent\s+in\s+`?#brief",
    re.IGNORECASE,
)
_KIND_PREFIX_RE = re.compile(
    r"^(?:\*{0,2})(INFORM|PROPOSE|TASK)(?:\*{0,2})(?:[:\s\-!]|$)",
    re.IGNORECASE,
)
_VERDICT_KIND_RE = re.compile(
    r"^(?:\*{0,2})(?:VERDICT|OUTCOME|DECISION|ACTION)\s*(?:\*{0,2}\s*:\s*\*{0,2}|:\s*\*{0,2})\s*(INFORM|PROPOSE|TASK|DISPATCH_TASK)\b",
    re.IGNORECASE,
)
_URGENT_WORD_RE = re.compile(r"(?<!not\s)\burgent\b", re.IGNORECASE)
_CALENDAR_START_LINE_RE = re.compile(
    r"^Start:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\b",
    re.MULTILINE,
)
_GMAIL_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_MONTH_NAME_PATTERN = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_WEEKDAY_FULL_RE = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
_WEEKDAY_ABBR_RE = re.compile(
    r"\b(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun|MON|TUE|WED|THU|FRI|SAT|SUN)\.?(?=\W|$)"
)
_MONTH_DAY_RE = re.compile(
    rf"\b{_MONTH_NAME_PATTERN}\.?\s+(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
_NUMERIC_DATE_RE = re.compile(
    r"(?<![/\d.])(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])(?:/(?:\d{2}|\d{4}))?(?![/\d])"
    r"|\b\d{4}-(?:1[0-2]|0[1-9])-(?:3[01]|[12]\d|0[1-9])\b"
)
_RELATIVE_DAY_RE = re.compile(
    r"\b(?:today|tomorrow|tonight|next\s+week)\b",
    re.IGNORECASE,
)
_TIME_WINDOW_RE = re.compile(
    r"\b(?:morning|afternoon|evening|noon)\b"
    r"|\b(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*(?:a\.?m|p\.?m)\.?(?=\W|$)",
    re.IGNORECASE,
)


def _resolve_cfg(
    cfg: BriefConfig | None = None,
    *,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
) -> BriefConfig:
    if cfg is not None:
        return cfg
    return BriefConfig.load(
        config_path=config_path or os.environ.get("BRIEF_CONFIG"),
        state_dir=state_dir or os.environ.get("BRIEF_STATE_DIR"),
        memory_dir=memory_dir or os.environ.get("BRIEF_MEMORY_DIR"),
    )


def _resolve_mode(cfg: BriefConfig, mode: str | None = None) -> str:
    raw = cfg.runtime_mode if mode is None else mode
    normalized = str(raw or "").strip().lower()
    if normalized not in VALID_RUNTIME_MODES:
        raise ValueError(
            f"Invalid daemon mode {raw!r}; expected one of {sorted(VALID_RUNTIME_MODES)}"
        )
    return normalized


def _daemon_file_stem(cfg: BriefConfig, mode: str | None = None) -> str:
    resolved_mode = _resolve_mode(cfg, mode)
    return "brief_daemon" if resolved_mode == "all" else f"brief_daemon_{resolved_mode}"


def pid_file_path(cfg: BriefConfig, mode: str | None = None) -> Path:
    return cfg.state_dir / f"{_daemon_file_stem(cfg, mode)}.pid"


def lock_file_path(cfg: BriefConfig, mode: str | None = None) -> Path:
    return cfg.state_dir / f"{_daemon_file_stem(cfg, mode)}.lock"


def log_file_path(cfg: BriefConfig, mode: str | None = None) -> Path:
    return cfg.state_dir / f"{_daemon_file_stem(cfg, mode)}.log"


def delivery_budget_path(cfg: BriefConfig) -> Path:
    return cfg.state_dir / "delivery_budget.json"


def deferred_deliveries_path(cfg: BriefConfig) -> Path:
    return cfg.state_dir / "deferred_deliveries.json"


def _resolve_tz_datetime(
    now: float | datetime | None,
    tz_name: str = "America/Los_Angeles",
) -> datetime:
    tz = ZoneInfo(tz_name)
    if now is None:
        return datetime.now(tz=UTC).astimezone(tz)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=tz)
        return now.astimezone(tz)
    return datetime.fromtimestamp(float(now), tz=UTC).astimezone(tz)


def _parse_hhmm(value: str) -> int:
    raw = str(value or "").strip()
    parts = raw.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time specification: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range HH:MM time specification: {value!r}")
    return hour * 60 + minute


def is_quiet_hours(cfg: BriefConfig, now: float | datetime | None = None) -> bool:
    """Return True if `now` falls within `cfg.quiet_hours_start..cfg.quiet_hours_end` in `cfg.timezone`."""
    start_min = _parse_hhmm(cfg.quiet_hours_start)
    end_min = _parse_hhmm(cfg.quiet_hours_end)
    if start_min == end_min:
        return False

    dt = _resolve_tz_datetime(now, tz_name=cfg.timezone)
    cur_min = dt.hour * 60 + dt.minute
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def parse_morning_inbox_sweep_cards_payload(response_text: str) -> list[dict[str, Any]] | None:
    """Parse structured multi-card Morning Inbox Sweep JSON, or return None if not sweep cards."""
    text = str(response_text or "").strip()
    if not (text.startswith("{") and text.endswith("}")):
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    payload_type = str(parsed.get("type") or "").strip().lower()
    if payload_type != "morning_inbox_sweep_cards":
        return None
    verdict = str(parsed.get("verdict") or "INFORM").strip().upper()
    if verdict in {"IGNORE", "NO_REPLY", "[NO_REPLY]", "NONE", "SILENT"}:
        return []
    raw_cards = parsed.get("cards")
    if not isinstance(raw_cards, list):
        return []

    normalized: list[dict[str, Any]] = []
    for raw_card in raw_cards:
        if not isinstance(raw_card, Mapping):
            continue
        title = " ".join(str(raw_card.get("title") or "").split()).strip()
        description = str(raw_card.get("description") or "").strip()
        if not title or not description:
            continue
        card: dict[str, Any] = {
            "kind": str(raw_card.get("kind") or "sweep").strip() or "sweep",
            "title": title,
            "description": description,
            "action_label": " ".join(str(raw_card.get("action_label") or "Archive").split()).strip()
            or "Archive",
        }
        tid = _normalize_gmail_thread_id(raw_card.get("thread_id"))
        if tid is not None:
            card["thread_id"] = tid
        raw_tids = raw_card.get("thread_ids")
        if isinstance(raw_tids, list):
            clean_tids = [
                norm
                for item in raw_tids
                if (norm := _normalize_gmail_thread_id(item)) is not None
            ]
            if clean_tids:
                card["thread_ids"] = clean_tids
        normalized.append(card)
    return normalized


def _strip_optional_json_fence(text: str) -> str:
    stripped = str(text or "").strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    return stripped


def _extract_brief_discord_request_text(raw_body: Any) -> str:
    """Extract the owner's `#brief` message text from an `intake/discord/brief` event body."""
    text = str(raw_body or "").strip()
    if not text:
        return ""
    if _BRIEF_PROTOCOL_MARKER in text:
        text = text.split(_BRIEF_PROTOCOL_MARKER, 1)[0].strip()
    lines = text.splitlines()
    if lines and lines[0].strip().lower().startswith("author:"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _sanitize_escalation_field(value: Any, *, max_len: int = 900) -> str:
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return ""
    text = text.replace(BRIEF_ZERO_ESCALATION_PREFIX, "[BRIEF Escalation]")
    text = text.replace("[ESCALATION FROM BRIEF IN #brief]:", "[Escalation from BRIEF]")
    if len(text) > max_len:
        text = text[: max(0, max_len - 3)].rstrip() + "..."
    return text


def _handoff_targets_zero(raw_to: Any) -> bool:
    if isinstance(raw_to, str):
        tokens = [part.strip().lower() for part in raw_to.split(",")]
    elif isinstance(raw_to, (list, tuple, set)):
        tokens = [str(part).strip().lower() for part in raw_to]
    else:
        return False
    return any(tok in {"zero", f"<@{ZERO_BOT_USER_ID}>", str(ZERO_BOT_USER_ID)} for tok in tokens)


def parse_zero_escalation_payload(response_text: str) -> dict[str, Any] | None:
    """Parse a structured BRIEF-to-Zero escalation response, or return None if not an escalation."""
    raw = str(response_text or "").strip()
    if not raw:
        return None

    unwrapped = _strip_optional_json_fence(raw)
    if unwrapped.startswith("{") and unwrapped.endswith("}"):
        try:
            parsed = json.loads(unwrapped)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, Mapping):
            verdict = str(parsed.get("verdict") or "").strip().upper()
            if verdict in {"IGNORE", "NO_REPLY", "[NO_REPLY]", "NONE", "SILENT"}:
                return None
            payload_type = str(parsed.get("type") or "").strip().lower()
            is_escalation_json = (
                payload_type in {"zero_escalation", "brief_zero_escalation", "escalate_zero"}
                or verdict in {"ESCALATE_ZERO", "ESCALATE_TO_ZERO"}
                or parsed.get("escalate_to_zero") is True
            )
            if is_escalation_json:
                request = _sanitize_escalation_field(
                    parsed.get("request")
                    or parsed.get("task")
                    or parsed.get("user_request")
                    or parsed.get("summary")
                    or parsed.get("description")
                )
                context = _sanitize_escalation_field(parsed.get("context"))
                reason = _sanitize_escalation_field(parsed.get("reason"))
                summary = _sanitize_escalation_field(parsed.get("summary"), max_len=300)
                if not any((request, context, reason, summary)):
                    return None
                return {
                    "request": request,
                    "context": context,
                    "reason": reason,
                    "summary": summary,
                    "author": _sanitize_escalation_field(parsed.get("author"), max_len=80),
                }

    fence_match = _HANDOFF_FENCE_RE.search(raw)
    if fence_match is not None:
        try:
            handoff_obj = json.loads(fence_match.group(1))
        except (json.JSONDecodeError, ValueError):
            handoff_obj = None
        if isinstance(handoff_obj, Mapping) and _handoff_targets_zero(
            handoff_obj.get("to") or handoff_obj.get("target")
        ):
            if str(handoff_obj.get("reply") or "").strip().lower() == "none":
                return None
            prose = _sanitize_escalation_field(_HANDOFF_FENCE_RE.sub("", raw).strip(), max_len=500)
            request = _sanitize_escalation_field(
                handoff_obj.get("request")
                or handoff_obj.get("subject")
                or handoff_obj.get("summary")
                or prose
            )
            context = _sanitize_escalation_field(handoff_obj.get("context") or prose)
            reason = _sanitize_escalation_field(handoff_obj.get("reason"))
            if not any((request, context, reason)):
                return None
            return {
                "request": request,
                "context": context,
                "reason": reason,
                "summary": "",
                "author": "",
            }

    lines = raw.splitlines()
    first_match = _ESCALATE_ZERO_LINE_RE.match(lines[0].strip()) if lines else None
    if first_match is not None:
        inline_req = first_match.group(1).strip()
        parsed_fields: dict[str, str] = {
            "request": "",
            "context": "",
            "reason": "",
            "summary": "",
        }
        extra_lines: list[str] = []
        if inline_req:
            extra_lines.append(inline_req)
        for line in lines[1:]:
            stripped_line = line.strip()
            if not stripped_line:
                continue
            matched_field = False
            for field_name in ("request", "context", "reason", "summary"):
                prefix = f"{field_name}:"
                if stripped_line.lower().startswith(prefix):
                    parsed_fields[field_name] = stripped_line[len(prefix) :].strip()
                    matched_field = True
                    break
            if not matched_field:
                extra_lines.append(stripped_line)

        if not parsed_fields["request"] and extra_lines:
            parsed_fields["request"] = " ".join(extra_lines)
        request = _sanitize_escalation_field(parsed_fields["request"])
        context = _sanitize_escalation_field(parsed_fields["context"])
        reason = _sanitize_escalation_field(parsed_fields["reason"])
        summary = _sanitize_escalation_field(parsed_fields["summary"], max_len=300)
        if not any((request, context, reason, summary)):
            return None
        return {
            "request": request,
            "context": context,
            "reason": reason,
            "summary": summary,
            "author": "",
        }

    return None


def build_brief_zero_escalation_message(
    escalation: Mapping[str, Any],
    *,
    event: Mapping[str, Any] | None = None,
    max_chars: int = _MAX_DISCORD_CHARS,
) -> str:
    """Format a mobile-friendly bot-to-bot escalation message tagging Zero in `#brief`."""
    ev = event or {}
    fallback_request = _sanitize_escalation_field(
        _extract_brief_discord_request_text(ev.get("body"))
    )
    request = _sanitize_escalation_field(escalation.get("request")) or fallback_request
    context = _sanitize_escalation_field(escalation.get("context"))
    reason = _sanitize_escalation_field(escalation.get("reason"))
    summary = _sanitize_escalation_field(escalation.get("summary"), max_len=300)

    if not summary or summary == request:
        summary = (
            "Handing this off to Zero since it requires access outside BRIEF's read-only container."
        )

    lines = [
        f"{BRIEF_ZERO_ESCALATION_PREFIX} <@{ZERO_BOT_USER_ID}>",
        summary,
    ]
    if request:
        lines.append(f"- **Request:** {request}")
    if context and context != request:
        lines.append(f"- **Context:** {context}")
    if reason:
        lines.append(f"- **Reason:** {reason}")

    rendered = _wrap_urls_in_angles(_replace_backtick_timestamps("\n".join(lines).strip()))
    if len(rendered) <= max_chars:
        return rendered
    return rendered[: max(0, max_chars - 3)].rstrip() + "..."


def parse_brief_react_directive(response_text: str) -> str | None:
    """Parse a stand-alone `[REACT: <emoji>]` directive, or return None."""
    raw = str(response_text or "")
    match = _BRIEF_REACT_ONLY_RE.fullmatch(raw)
    if match is None:
        return None
    emoji = match.group(1).strip()
    if not emoji or len(emoji) > 64 or "\n" in emoji or "\r" in emoji or "[" in emoji or "]" in emoji:
        return None
    return emoji


def resolve_brief_reaction_target(
    event: Mapping[str, Any] | None,
    *,
    default_channel_id: int,
) -> tuple[int, str] | None:
    """Resolve `(channel_id, message_id)` for a `#brief` reaction from an event payload."""
    if not isinstance(event, Mapping):
        return None

    channel_id = 0
    raw_ch = event.get("channel_id")
    if raw_ch is not None and not isinstance(raw_ch, bool):
        try:
            channel_id = int(str(raw_ch).strip())
        except (TypeError, ValueError):
            channel_id = 0

    body = str(event.get("body") or "")
    if channel_id <= 0 and body:
        ch_match = _DISCORD_CHANNEL_ID_LINE_RE.search(body)
        if ch_match is not None:
            try:
                channel_id = int(ch_match.group(1))
            except (TypeError, ValueError):
                channel_id = 0

    if channel_id <= 0:
        try:
            channel_id = int(default_channel_id)
        except (TypeError, ValueError):
            return None
    if channel_id <= 0:
        return None

    msg_id = ""
    raw_msg = event.get("message_id")
    if raw_msg is not None and not isinstance(raw_msg, bool):
        cand = str(raw_msg).strip()
        if _DISCORD_MSG_ID_RE.fullmatch(cand):
            msg_id = cand

    if not msg_id and body:
        msg_match = _DISCORD_MESSAGE_ID_LINE_RE.search(body)
        if msg_match is not None:
            cand = msg_match.group(1).strip()
            if _DISCORD_MSG_ID_RE.fullmatch(cand):
                msg_id = cand

    if not msg_id:
        ext_id = str(event.get("external_id") or "").strip()
        if ext_id.startswith("discord:"):
            cand = ext_id[len("discord:") :].strip()
            if _DISCORD_MSG_ID_RE.fullmatch(cand):
                msg_id = cand

    if not msg_id:
        return None
    return channel_id, msg_id


def add_brief_discord_reaction(
    channel_id: int,
    message_id: int | str,
    emoji: str = "✅",
    *,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    timeout: float = 15.0,
) -> bool:
    """Add an emoji reaction to a Discord message via REST API (`PUT .../reactions/{emoji}/@me`)."""
    if isinstance(channel_id, bool) or isinstance(message_id, bool):
        return False
    try:
        ch_id = int(channel_id)
    except (TypeError, ValueError):
        return False
    if ch_id <= 0:
        return False

    msg_id = str(message_id or "").strip()
    if not msg_id or not _DISCORD_MSG_ID_RE.fullmatch(msg_id):
        return False

    clean_emoji = str(emoji or "").strip()
    if clean_emoji.startswith("<") and clean_emoji.endswith(">") and ":" in clean_emoji:
        inner = clean_emoji[1:-1]
        if inner.startswith("a:"):
            inner = inner[2:]
        elif inner.startswith(":"):
            inner = inner[1:]
        clean_emoji = inner.strip()
    if not clean_emoji:
        return False

    bot_token = _resolve_discord_bot_token(secrets_path=secrets_path)
    if not bot_token:
        logger.warning("DISCORD_BOT_TOKEN not configured; cannot add BRIEF Discord reaction.")
        return False

    encoded_emoji = urllib.parse.quote(clean_emoji, safe="")
    url = f"{_DISCORD_API_BASE}/channels/{ch_id}/messages/{msg_id}/reactions/{encoded_emoji}/@me"
    req = urllib.request.Request(
        url,
        data=b"",
        headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": _DISCORD_USER_AGENT,
            "Content-Length": "0",
        },
        method="PUT",
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            resp.read()
        return True
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        OSError,
        TimeoutError,
        ValueError,
    ) as exc:
        logger.warning(
            "Failed to add BRIEF Discord reaction %r on %s/%s: %s",
            clean_emoji,
            ch_id,
            msg_id,
            exc,
        )
        return False


def append_brief_discord_interactive_guidance(system_prompt: str, *, tag: str) -> str:
    """Append interactive `#brief` completion-reaction guidance for `intake/discord/brief`."""
    base = str(system_prompt or "").strip()
    if str(tag or "").strip() != "intake/discord/brief":
        return base
    if "[REACT: ✅]" in base:
        return base
    if not base:
        return _BRIEF_DISCORD_INTERACTIVE_GUIDANCE
    return f"{base}\n\n{_BRIEF_DISCORD_INTERACTIVE_GUIDANCE}"


def should_deliver_response(response_text: str) -> tuple[bool, str]:
    """Classify a BRIEF router response into `(should_deliver, kind)`."""
    text = str(response_text or "").strip()
    if not text:
        return False, "ignore"

    if parse_brief_react_directive(text) is not None:
        return True, "react"

    sweep_cards = parse_morning_inbox_sweep_cards_payload(text)
    if sweep_cards is not None:
        return (True, "inform") if sweep_cards else (False, "ignore")

    if parse_zero_escalation_payload(text) is not None:
        return True, "escalate_zero"

    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and "verdict" in parsed:
            verdict = str(parsed.get("verdict") or "").strip().upper()
            if verdict in {"IGNORE", "NO_REPLY", "[NO_REPLY]", "NONE", "SILENT"}:
                return False, "ignore"
            if verdict.startswith("PROPOSE"):
                return True, "propose"
            if verdict.startswith("TASK") or verdict == "DISPATCH_TASK":
                return True, "task"
            if verdict in {"INFORM", "URGENT"}:
                return True, "inform"
            return True, verdict.lower() or "summary"

    upper = text.upper()
    if "[NO_REPLY]" in upper:
        return False, "ignore"
    if _SILENT_PHRASE_RE.search(text[:400]) and len(text) < 600:
        return False, "ignore"
    if _IGNORE_PREFIX_RE.match(text) or _VERDICT_IGNORE_RE.match(text):
        return False, "ignore"

    first_line = text.splitlines()[0].strip()
    match = _KIND_PREFIX_RE.match(first_line) or _VERDICT_KIND_RE.match(first_line)
    if match:
        token = match.group(1).upper()
        if token == "DISPATCH_TASK":
            return True, "task"
        return True, token.lower()

    return True, "summary"


def _replace_backtick_timestamps(text: str) -> str:
    """Convert backtick-wrapped clock timestamps (`8:05am`, `8:00 AM PT`) to bold (`**8:05am**`)."""

    def _sub(match: re.Match[str]) -> str:
        inner = match.group(1)
        if inner is None:
            return match.group(0)
        time_match = _BACKTICK_TIME_INNER_RE.match(inner)
        if not time_match:
            return match.group(0)
        return f"**{time_match.group(1).strip()}**"

    return _BACKTICK_OR_FENCE_RE.sub(_sub, text)


def _format_discord_message(response_text: str, max_chars: int = _MAX_DISCORD_CHARS) -> str:
    text = str(response_text or "").strip()
    sweep_cards = parse_morning_inbox_sweep_cards_payload(text)
    escalation = parse_zero_escalation_payload(text) if sweep_cards is None else None
    if escalation is not None:
        return build_brief_zero_escalation_message(escalation, max_chars=max_chars)
    if sweep_cards is not None:
        text = "\n\n".join(
            f"**{card['title']}**\n{card['description']}" for card in sweep_cards
        ).strip()
    elif text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and "verdict" in parsed and "summary" in parsed:
            verdict = str(parsed.get("verdict") or "INFORM").strip().upper()
            session = str(parsed.get("session") or "").strip()
            summary = str(parsed.get("summary") or "").strip()
            prefix = f"**[{verdict}]**"
            if session:
                prefix = f"{prefix} `{session}`"
            text = f"{prefix} {summary}".strip()

    cleaned = _replace_backtick_timestamps(text)
    wrapped = _wrap_urls_in_angles(cleaned)
    if len(wrapped) <= max_chars:
        return wrapped
    choices_match = _BRIEF_CHOICES_TRAILING_RE.search(wrapped)
    if choices_match is not None:
        body = wrapped[: choices_match.start()].rstrip()
        choices_suffix = wrapped[choices_match.start() :].strip()
        if len(body) > max_chars:
            body = body[: max_chars - 3].rstrip() + "..."
        return f"{body}\n\n{choices_suffix}" if body else choices_suffix
    return wrapped[: max_chars - 3].rstrip() + "..."


def _truncate_embed_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3].rstrip() + "..."


def classify_brief_category(
    response_text: str,
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    kind: str = "",
    urgent: bool = False,
) -> tuple[str, int]:
    """Classify a BRIEF message into `(category_label, discord_embed_color)`."""
    ev = event or {}
    clean_tag = str(tag or "").strip().lower()
    clean_kind = str(kind or "").strip().lower()
    source = str(ev.get("source") or "").strip().lower()
    sender = str(ev.get("sender") or "").strip().lower()
    body = str(ev.get("body") or "").strip().lower()
    external_id = str(ev.get("external_id") or "").strip().lower()
    text_lower = str(response_text or "").strip().lower()

    is_prep = bool(
        external_id.startswith("prep:")
        or "[prep reminder" in body
        or ev.get("imminent") is True
        or clean_tag.startswith("timer/prep")
        or (
            clean_tag.startswith("intake/calendar/")
            and any(
                tok in text_lower or tok in body
                for tok in ("prep", "starts in", "starting in")
            )
        )
    )
    if urgent or is_prep:
        return ("Urgent", BRIEF_EMBED_COLORS["Urgent"])

    if (
        clean_tag.startswith("timer/morning-brief")
        or str(ev.get("type") or "").strip().lower() == "morning_brief"
    ):
        return ("Morning Brief", BRIEF_EMBED_COLORS["Morning Brief"])

    if (
        clean_tag == "internal/review"
        or clean_tag.startswith(
            (
                "internal/review/",
                "timer/evening-radar",
                "timer/dated-reminders",
                "timer/weekly-proactive-digest",
            )
        )
        or external_id.startswith(("dated-reminders-", "weekly-proactive-digest-"))
        or str(ev.get("type") or "").strip().lower()
        in {"evening_radar", "daily_review", "dated_reminders", "weekly_proactive_digest"}
    ):
        return ("Tasks & Radar", BRIEF_EMBED_COLORS["Tasks & Radar"])

    if _is_response_urgent(response_text, urgent=False):
        return ("Urgent", BRIEF_EMBED_COLORS["Urgent"])

    if (
        clean_tag.startswith(("timer/marketing-sweep", "timer/morning-inbox-sweep"))
        or external_id.startswith("morning-inbox-sweep-")
        or str(ev.get("type") or "").strip().lower()
        in {"marketing_sweep", "morning_inbox_sweep"}
    ):
        return ("Inbox", BRIEF_EMBED_COLORS["Inbox"])

    if (
        clean_tag.startswith(
            (
                "timer/birthday-reminder",
                "timer/social-last-seen",
                "timer/core-friends-reconnect",
            )
        )
        or external_id.startswith(
            (
                "birthday-reminder-",
                "social-last-seen-",
                "core-friends-reconnect-",
            )
        )
        or str(ev.get("type") or "").strip().lower()
        in {"birthday_reminder", "social_last_seen_review", "core_friends_reconnect"}
    ):
        return ("School & Family", BRIEF_EMBED_COLORS["School & Family"])

    combined = "\n".join(part for part in (clean_tag, sender, body, text_lower) if part)
    if _DELIVERY_SIGNAL_RE.search(combined):
        return ("Deliveries", BRIEF_EMBED_COLORS["Deliveries"])

    if _SCHOOL_FAMILY_RE.search(combined):
        return ("School & Family", BRIEF_EMBED_COLORS["School & Family"])

    if clean_kind == "task":
        return ("Tasks & Radar", BRIEF_EMBED_COLORS["Tasks & Radar"])

    if clean_tag.startswith("intake/gmail/") or source == "gmail":
        return ("Inbox", BRIEF_EMBED_COLORS["Inbox"])

    return ("BRIEF", BRIEF_EMBED_COLORS["BRIEF"])


def build_brief_discord_embed(
    formatted_text: str,
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    kind: str = "",
    urgent: bool = False,
    tz_name: str = "America/Los_Angeles",
    now: float | datetime | None = None,
) -> dict[str, Any]:
    """Build a category color-coded Discord embed card without a footer."""
    del tz_name, now
    display_text, _ = extract_brief_next_step_buttons(str(formatted_text or ""))
    category_label, color = classify_brief_category(
        display_text,
        tag=tag,
        event=event,
        kind=kind,
        urgent=urgent,
    )

    raw_text = display_text.strip()
    lines = raw_text.splitlines()
    first_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip():
            first_idx = idx
            break

    title = category_label
    description = raw_text

    if first_idx is not None:
        first_line = lines[first_idx].strip()
        heading_match = _MD_HEADING_LINE_RE.match(first_line)
        bold_match = _STANDALONE_BOLD_LINE_RE.match(first_line)
        extracted_title: str | None = None
        if heading_match:
            candidate = heading_match.group(1).strip()
            inner_bold = _STANDALONE_BOLD_LINE_RE.match(candidate)
            if inner_bold:
                candidate = inner_bold.group(1).strip()
            if candidate:
                extracted_title = candidate
        elif bold_match:
            candidate = bold_match.group(1).strip()
            if candidate:
                extracted_title = candidate

        if extracted_title is not None:
            title = extracted_title
            description = "\n".join(lines[first_idx + 1 :]).strip()

    return {
        "title": _truncate_embed_text(title, 256),
        "description": _truncate_embed_text(description, 4096),
        "color": color,
    }


def _normalize_gmail_thread_id(raw: Any) -> str | None:
    if raw is None:
        return None
    candidate = str(raw).strip()
    if not candidate:
        return None
    lower = candidate.lower()
    if lower.startswith("gmail:"):
        candidate = candidate[6:].strip()
    elif lower.startswith("thread:"):
        candidate = candidate[7:].strip()
    if not candidate or "@" in candidate:
        return None
    if not _GMAIL_THREAD_ID_RE.fullmatch(candidate):
        return None
    return candidate


def extract_gmail_thread_id(
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
) -> str | None:
    """Extract a validated Gmail thread ID strictly from trusted metadata fields."""
    ev = event or {}
    source = str(ev.get("source") or "").strip().lower()

    tid = _normalize_gmail_thread_id(ev.get("thread_id"))
    if tid is not None:
        return tid

    clean_tag = str(tag or "").strip()
    if clean_tag.lower().startswith("intake/gmail/"):
        leaf = clean_tag[len("intake/gmail/") :].strip().rsplit("/", 1)[-1].strip()
        if leaf.lower() != "all":
            tid = _normalize_gmail_thread_id(leaf)
            if tid is not None:
                return tid

    if source == "gmail":
        for field in ("key", "external_id"):
            tid = _normalize_gmail_thread_id(ev.get(field))
            if tid is not None:
                return tid

    return None


def _has_calendar_time_signal(
    text: str,
    event: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when the formatted card or structured schedule metadata mentions a date/time."""
    ev = event or {}
    if any(ev.get(k) is not None for k in ("start", "starts_at", "start_ts")):
        return True
    sample = str(text or "").strip()
    if not sample:
        return False
    return bool(
        _WEEKDAY_FULL_RE.search(sample)
        or _WEEKDAY_ABBR_RE.search(sample)
        or _MONTH_DAY_RE.search(sample)
        or _NUMERIC_DATE_RE.search(sample)
        or _RELATIVE_DAY_RE.search(sample)
        or _TIME_WINDOW_RE.search(sample)
    )


def build_brief_fyi_components(
    formatted_text: str,
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    kind: str = "",
) -> list[dict[str, Any]]:
    """Build a Discord ActionRow for Gmail FYI cards with link, archive, draft, and optional calendar."""
    ev = event or {}
    source = str(ev.get("source") or "").strip().lower()
    clean_tag = str(tag or "").strip().lower()
    clean_kind = str(kind or "").strip().lower()

    if not (source == "gmail" or clean_tag.startswith("intake/gmail/")):
        return []
    if clean_kind in {"propose", "alert"}:
        return []

    thread_id = extract_gmail_thread_id(tag=tag, event=ev)
    if not thread_id:
        return []

    buttons: list[dict[str, Any]] = [
        {
            "type": 2,
            "style": 5,
            "label": "Open in Gmail",
            "url": f"https://mail.google.com/mail/u/0/#all/{thread_id}",
        },
        {
            "type": 2,
            "style": 2,
            "label": "Archive",
            "custom_id": f"brief_fyi:archive:{thread_id}",
        },
        {
            "type": 2,
            "style": 2,
            "label": "Draft Reply",
            "custom_id": f"brief_fyi:draft:{thread_id}",
        },
    ]
    if _has_calendar_time_signal(formatted_text, event=ev):
        buttons.append(
            {
                "type": 2,
                "style": 2,
                "label": "Check Calendar",
                "custom_id": f"brief_fyi:calendar:{thread_id}",
            }
        )

    return [{"type": 1, "components": buttons}]


def _normalize_brief_next_step_labels(
    raw_labels: Sequence[str],
    *,
    max_items: int | None = _MAX_BRIEF_NEXT_STEP_BUTTONS,
) -> list[str]:
    """Trim, collapse whitespace, truncate to 80 chars, deduplicate, and optionally cap."""
    labels: list[str] = []
    seen: set[str] = set()
    for raw in raw_labels:
        cleaned = " ".join(str(raw or "").split())
        if not cleaned:
            continue
        if len(cleaned) > _MAX_DISCORD_BUTTON_LABEL_CHARS:
            cleaned = cleaned[:_MAX_DISCORD_BUTTON_LABEL_CHARS].rstrip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        labels.append(cleaned)
        if max_items is not None and len(labels) >= max_items:
            break
    return labels


def _is_supported_brief_next_step_label(label: str) -> bool:
    """Return False when a button label requests an unsupported or prohibited capability."""
    cleaned = " ".join(str(label or "").split()).strip()
    if not cleaned:
        return False
    return not any(pattern.search(cleaned) for pattern in _UNSUPPORTED_BRIEF_NEXT_STEP_PATTERNS)


def extract_brief_next_step_buttons(text: str) -> tuple[str, list[str]]:
    """Extract and strip a trailing `[CHOICES: ...]` marker from BRIEF response text."""
    raw = str(text or "")
    match = _BRIEF_CHOICES_TRAILING_RE.search(raw)
    if match is None:
        return raw, []
    display_text = raw[: match.start()].rstrip()
    labels = _normalize_brief_next_step_labels(match.group(1).split("|"))
    return display_text, labels


def build_brief_next_step_components(
    labels: Sequence[str],
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    formatted_text: str = "",
    kind: str = "",
) -> list[dict[str, Any]]:
    """Build contextual `brief_next:` ActionRows, preserving Gmail link access and FYI fallback."""
    normalized_labels = [
        lbl
        for lbl in _normalize_brief_next_step_labels(labels, max_items=None)
        if _is_supported_brief_next_step_label(lbl)
    ][:_MAX_BRIEF_NEXT_STEP_BUTTONS]
    if not normalized_labels:
        return build_brief_fyi_components(
            formatted_text,
            tag=tag,
            event=event,
            kind=kind,
        )

    nonce = uuid.uuid4().hex[:8]
    choice_buttons: list[dict[str, Any]] = [
        {
            "type": 2,
            "style": 2,
            "label": label,
            "custom_id": f"brief_next:{idx}:{nonce}",
        }
        for idx, label in enumerate(normalized_labels)
    ]

    ev = event or {}
    source = str(ev.get("source") or "").strip().lower()
    clean_tag = str(tag or "").strip().lower()
    is_sweep_single_thread = (
        clean_tag.startswith("timer/morning-inbox-sweep")
        or str(ev.get("type") or "").strip().lower() == "morning_inbox_sweep"
    ) and _normalize_gmail_thread_id(ev.get("thread_id")) is not None
    thread_id = (
        extract_gmail_thread_id(tag=tag, event=ev)
        if (source == "gmail" or clean_tag.startswith("intake/gmail/") or is_sweep_single_thread)
        else None
    )
    if not thread_id:
        return [{"type": 1, "components": choice_buttons}]

    gmail_button: dict[str, Any] = {
        "type": 2,
        "style": 5,
        "label": "Open in Gmail",
        "url": f"https://mail.google.com/mail/u/0/#all/{thread_id}",
    }
    if len(choice_buttons) <= 4:
        return [{"type": 1, "components": [gmail_button, *choice_buttons]}]
    return [
        {"type": 1, "components": choice_buttons},
        {"type": 1, "components": [gmail_button]},
    ]


def _is_response_urgent(
    response_text: str,
    *,
    urgent: bool = False,
) -> bool:
    """Daytime proactive-budget urgency check; never used to bypass quiet hours."""
    if urgent:
        return True
    text = str(response_text or "").strip()
    if not text:
        return False
    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            verdict = str(parsed.get("verdict") or "").strip().upper()
            if verdict == "URGENT":
                return True
            if _URGENT_WORD_RE.search(str(parsed.get("summary") or "")):
                return True
    return bool(_URGENT_WORD_RE.search(text))


def _extract_calendar_start_ts(event: Mapping[str, Any], tz_name: str) -> float | None:
    raw_ts = event.get("start_ts")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        return float(raw_ts)

    for key in ("starts_at", "start"):
        val = event.get(key)
        if isinstance(val, Mapping):
            val = val.get("dateTime")
        if isinstance(val, str) and val.strip():
            norm = val.strip()
            if norm.endswith("Z"):
                norm = norm[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(norm)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo(tz_name))
            return float(dt.timestamp())

    body = event.get("body")
    if isinstance(body, str) and body:
        match = _CALENDAR_START_LINE_RE.search(body)
        if match:
            try:
                dt = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M").replace(
                    tzinfo=ZoneInfo(tz_name)
                )
                return float(dt.timestamp())
            except ValueError:
                return None
    return None


def is_quiet_hours_bypass_eligible(
    cfg: BriefConfig,
    *,
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> tuple[bool, str]:
    """Deterministically check whether an event is eligible to bypass quiet hours.

    Returns `(True, reason)` ONLY when:
      a) owner-initiated / trusted event (`event.get('trusted') is True` or
         `tag == 'intake/discord/brief'`), OR
      b) sender email matches `cfg.vip_senders` or `cfg.allowlisted_emails`, OR
      c) imminent calendar event (`source == 'calendar'` and
         `starts_within_minutes <= cfg.imminent_event_minutes` or `imminent is True`).
    """
    ev = event or {}
    clean_tag = str(tag or "").strip()
    source = str(ev.get("source") or "").strip().lower()

    if ev.get("trusted") is True or (
        clean_tag == "intake/discord/brief" and ev.get("trusted") is not False
    ):
        return True, "trusted_owner"

    sender_addr = _normalize_email(str(ev.get("sender") or ""))
    if sender_addr:
        allow_set = {e.lower() for e in cfg.allowlisted_emails}
        if sender_addr in allow_set:
            return True, "allowlisted_sender"
        vip_set = {e.lower() for e in cfg.vip_senders}
        if sender_addr in vip_set:
            return True, "vip_sender"

    if source == "calendar":
        if ev.get("imminent") is True:
            return True, "imminent_calendar"
        imminent_limit = max(0, int(cfg.imminent_event_minutes))
        raw_swm = ev.get("starts_within_minutes")
        if raw_swm is not None and not isinstance(raw_swm, bool):
            try:
                mins = float(raw_swm)
            except (TypeError, ValueError):
                mins = -1.0
            if imminent_limit > 0 and 0.0 <= mins <= float(imminent_limit):
                return True, "imminent_calendar"
        else:
            start_ts = _extract_calendar_start_ts(ev, cfg.timezone)
            if start_ts is not None:
                now_ts = float(time.time() if now is None else now)
                mins = (start_ts - now_ts) / 60.0
                if imminent_limit > 0 and 0.0 <= mins <= float(imminent_limit):
                    return True, "imminent_calendar"

    return False, "not_eligible"


class BriefDeliveryGate:
    """Enforces quiet hours, IGNORE suppression, and daily proactive noise budget."""

    def __init__(
        self,
        config: BriefConfig,
        *,
        secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
        now_fn: Callable[[], float] | None = None,
        post_fn: Callable[[int, str], bool] | None = None,
        react_fn: Callable[[int, str, str], bool] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.config = config
        self.secrets_path = secrets_path
        self._now_fn = now_fn or time.time
        self._post_fn = post_fn
        self._react_fn = react_fn
        self.timeout = float(timeout)
        self._lock = threading.Lock()

    def is_quiet_hours(self, now: float | datetime | None = None) -> bool:
        return is_quiet_hours(self.config, now=now)

    @staticmethod
    def should_deliver_response(response_text: str) -> tuple[bool, str]:
        return should_deliver_response(response_text)

    def _pt_date_key(self, now: float | datetime | None = None) -> tuple[str, float]:
        resolved = self._now_fn() if now is None else now
        dt = _resolve_tz_datetime(resolved, tz_name=self.config.timezone)
        return dt.strftime("%Y-%m-%d"), dt.timestamp()

    def _load_budget_unlocked(self) -> dict[str, dict[str, Any]]:
        path = delivery_budget_path(self.config)
        if not path.is_file():
            return {}
        try:
            raw = path.read_text(encoding="utf-8").strip()
            if not raw:
                return {}
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        days = data.get("days")
        if not isinstance(days, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for key, val in days.items():
            if isinstance(key, str) and isinstance(val, dict):
                cleaned[key] = dict(val)
        return cleaned

    def _save_budget_unlocked(self, days: dict[str, dict[str, Any]], today_key: str) -> None:
        # Retain recent days only to keep state compact.
        kept_keys = sorted(days.keys())[-14:]
        pruned = {k: days[k] for k in kept_keys}
        _atomic_write_json(
            delivery_budget_path(self.config),
            {"today_pt": today_key, "days": pruned},
        )

    def _get_proactive_count_unlocked(self, date_key: str) -> int:
        days = self._load_budget_unlocked()
        entry = days.get(date_key) or {}
        try:
            return max(0, int(entry.get("proactive_sent", 0)))
        except (TypeError, ValueError):
            return 0

    def _get_overnight_bypass_count_unlocked(self, date_key: str) -> int:
        days = self._load_budget_unlocked()
        entry = days.get(date_key) or {}
        try:
            return max(0, int(entry.get("overnight_bypasses", 0)))
        except (TypeError, ValueError):
            return 0

    def _record_send_unlocked(
        self,
        date_key: str,
        now_ts: float,
        *,
        proactive: bool,
        urgent: bool,
        owner_initiated: bool,
        overnight_bypass: bool = False,
    ) -> int:
        days = self._load_budget_unlocked()
        entry = dict(days.get(date_key) or {})
        proactive_count = max(0, int(entry.get("proactive_sent", 0)))
        owner_count = max(0, int(entry.get("owner_sent", 0)))
        urgent_count = max(0, int(entry.get("urgent_sent", 0)))
        overnight_bypasses = max(0, int(entry.get("overnight_bypasses", 0)))

        if proactive:
            proactive_count += 1
        if owner_initiated:
            owner_count += 1
        if urgent:
            urgent_count += 1
        if overnight_bypass:
            overnight_bypasses += 1

        days[date_key] = {
            "proactive_sent": proactive_count,
            "owner_sent": owner_count,
            "urgent_sent": urgent_count,
            "overnight_bypasses": overnight_bypasses,
            "updated_at": now_ts,
        }
        self._save_budget_unlocked(days, date_key)
        return proactive_count

    def _load_deferred_unlocked(self) -> list[dict[str, Any]]:
        path = deferred_deliveries_path(self.config)
        if not path.is_file():
            return []
        try:
            raw = path.read_text(encoding="utf-8").strip()
            if not raw:
                return []
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        items = data.get("items")
        if not isinstance(items, list):
            return []
        return [dict(item) for item in items if isinstance(item, dict)]

    def _save_deferred_unlocked(self, items: list[dict[str, Any]]) -> None:
        _atomic_write_json(deferred_deliveries_path(self.config), {"items": items})

    def _react_discord(self, channel_id: int, message_id: str, emoji: str) -> bool:
        if self._react_fn is not None:
            return bool(self._react_fn(int(channel_id), str(message_id), str(emoji)))
        if self.config.dry_run:
            return True
        return add_brief_discord_reaction(
            int(channel_id),
            str(message_id),
            str(emoji),
            secrets_path=self.secrets_path,
            timeout=self.timeout,
        )

    def _deliver_reaction(
        self,
        emoji: str,
        *,
        tag: str,
        event: Mapping[str, Any] | None,
        quiet: bool,
        limit: int,
        date_key: str,
        now_ts: float,
    ) -> dict[str, Any]:
        target = resolve_brief_reaction_target(
            event,
            default_channel_id=int(self.config.channel_id),
        )
        if target is None:
            with self._lock:
                used = self._get_proactive_count_unlocked(date_key)
            return {
                "delivered": False,
                "status": "suppressed_missing_reaction_target",
                "kind": "react",
                "reaction": emoji,
                "tag": tag,
                "quiet_hours": quiet,
                "budget_used": used,
                "budget_limit": limit,
            }

        ch_id, msg_id = target
        with self._lock:
            used = self._get_proactive_count_unlocked(date_key)
            ok = self._react_discord(ch_id, msg_id, emoji)
            if not ok:
                return {
                    "delivered": False,
                    "status": "send_failed",
                    "kind": "react",
                    "reaction": emoji,
                    "channel_id": ch_id,
                    "message_id": msg_id,
                    "tag": tag,
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }
            new_used = self._record_send_unlocked(
                date_key,
                now_ts,
                proactive=False,
                urgent=False,
                owner_initiated=True,
                overnight_bypass=False,
            )
            return {
                "delivered": True,
                "status": "dry_run" if self.config.dry_run and self._react_fn is None else "reacted",
                "kind": "react",
                "reaction": emoji,
                "channel_id": ch_id,
                "message_id": msg_id,
                "tag": tag,
                "quiet_hours": quiet,
                "budget_used": new_used,
                "budget_limit": limit,
            }

    def _dispatch_discord(
        self,
        content: str,
        *,
        embeds: Sequence[Mapping[str, Any]] | None = None,
        components: Sequence[Mapping[str, Any]] | None = None,
        strip_push_preview: bool = True,
    ) -> bool:
        if self._post_fn is not None:
            return bool(self._post_fn(int(self.config.channel_id), content))
        if self.config.dry_run:
            return True
        dispatch_content = "" if embeds else content
        return dispatch_brief_discord_message(
            int(self.config.channel_id),
            dispatch_content,
            secrets_path=self.secrets_path,
            use_webhook=self.config.use_webhook,
            webhook_name=self.config.webhook_name,
            webhook_avatar_url=self.config.webhook_avatar_url,
            embeds=embeds,
            components=components,
            timeout=self.timeout,
            strip_push_preview=strip_push_preview,
        )

    def _deliver_sweep_cards(
        self,
        sweep_cards: list[dict[str, Any]],
        *,
        tag: str,
        event: Mapping[str, Any] | None,
        is_owner: bool,
        is_urgent: bool,
        quiet: bool,
        limit: int,
        date_key: str,
        now_ts: float,
    ) -> dict[str, Any]:
        event_source = str((event or {}).get("source") or "").strip().lower()
        if not sweep_cards:
            with self._lock:
                used = self._get_proactive_count_unlocked(date_key)
            return {
                "delivered": False,
                "status": "suppressed_ignore",
                "kind": "inform",
                "quiet_hours": quiet,
                "budget_used": used,
                "budget_limit": limit,
            }

        with self._lock:
            used = self._get_proactive_count_unlocked(date_key)
            overnight_used = self._get_overnight_bypass_count_unlocked(date_key)
            overnight_limit = max(0, int(self.config.max_overnight_bypasses))
            bypass_granted = False
            bypass_reason = ""

            if quiet and not is_owner:
                eligible, bypass_reason = is_quiet_hours_bypass_eligible(
                    self.config,
                    tag=tag,
                    event=event,
                    now=now_ts,
                )
                if not eligible or overnight_used >= overnight_limit:
                    defer_reason = (
                        "quiet_hours_bypass_cap"
                        if eligible and overnight_used >= overnight_limit
                        else "quiet_hours"
                    )
                    items = self._load_deferred_unlocked()
                    for card in sweep_cards:
                        card_body = _wrap_urls_in_angles(
                            _replace_backtick_timestamps(
                                f"**{card['title']}**\n{card['description']}"
                            )
                        )
                        action_label = str(card.get("action_label") or "Archive").strip()
                        deferred_content = f"{card_body}\n\n[CHOICES: {action_label}]"
                        items.append(
                            {
                                "id": uuid.uuid4().hex[:12],
                                "kind": "inform",
                                "tag": tag,
                                "event_id": (event or {}).get("id"),
                                "source": event_source,
                                "sender": str((event or {}).get("sender") or ""),
                                "key": str((event or {}).get("key") or ""),
                                "external_id": str((event or {}).get("external_id") or ""),
                                "thread_id": str(card.get("thread_id") or ""),
                                "urgent": bool(is_urgent),
                                "content": deferred_content,
                                "queued_at": now_ts,
                                "queued_at_pt": _format_pt_timestamp(
                                    now_ts, tz_name=self.config.timezone
                                ),
                                "reason": defer_reason,
                            }
                        )
                    self._save_deferred_unlocked(items)
                    return {
                        "delivered": False,
                        "status": "deferred_quiet_hours",
                        "kind": "inform",
                        "quiet_hours": True,
                        "budget_used": used,
                        "budget_limit": limit,
                        "overnight_bypasses_used": overnight_used,
                        "overnight_bypasses_limit": overnight_limit,
                        "bypass_reason": defer_reason,
                        "card_count": len(sweep_cards),
                    }
                bypass_granted = True

            is_proactive = not is_owner and not is_urgent and not bypass_granted
            if is_proactive and limit > 0 and used >= limit:
                return {
                    "delivered": False,
                    "status": "suppressed_budget",
                    "kind": "inform",
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }

            sent_cards: list[str] = []
            for card in sweep_cards:
                card_display = _wrap_urls_in_angles(
                    _replace_backtick_timestamps(
                        f"**{card['title']}**\n{card['description']}"
                    )
                )
                card_event = dict(event or {})
                card_event["type"] = "morning_inbox_sweep"
                single_tid = _normalize_gmail_thread_id(card.get("thread_id"))
                if single_tid is not None:
                    card_event["thread_id"] = single_tid
                else:
                    card_event.pop("thread_id", None)

                embed = build_brief_discord_embed(
                    card_display,
                    tag=tag,
                    event=card_event,
                    kind="inform",
                    urgent=is_urgent,
                    tz_name=self.config.timezone,
                    now=now_ts,
                )
                action_label = str(card.get("action_label") or "Archive").strip()
                components = build_brief_next_step_components(
                    [action_label],
                    tag=tag,
                    event=card_event,
                    formatted_text=card_display,
                    kind="inform",
                )
                if not self._dispatch_discord(
                    card_display,
                    embeds=[embed],
                    components=components or None,
                ):
                    if not sent_cards:
                        return {
                            "delivered": False,
                            "status": "send_failed",
                            "kind": "inform",
                            "quiet_hours": quiet,
                            "budget_used": used,
                            "budget_limit": limit,
                        }
                    break
                sent_cards.append(card_display)

            record_overnight_bypass = bool(quiet and not is_owner and bypass_granted)
            new_used = self._record_send_unlocked(
                date_key,
                now_ts,
                proactive=is_proactive,
                urgent=is_urgent,
                owner_initiated=is_owner,
                overnight_bypass=record_overnight_bypass,
            )
            result: dict[str, Any] = {
                "delivered": True,
                "status": "dry_run" if self.config.dry_run and self._post_fn is None else "sent",
                "kind": "inform",
                "quiet_hours": quiet,
                "budget_used": new_used,
                "budget_limit": limit,
                "content": "\n\n".join(sent_cards),
                "card_count": len(sent_cards),
            }
            if record_overnight_bypass:
                result["overnight_bypasses_used"] = overnight_used + 1
                result["overnight_bypasses_limit"] = overnight_limit
                result["bypass_reason"] = bypass_reason
            return result

    def _deliver_zero_escalation(
        self,
        escalation: Mapping[str, Any],
        *,
        tag: str,
        event: Mapping[str, Any] | None,
        quiet: bool,
        limit: int,
        date_key: str,
        now_ts: float,
    ) -> dict[str, Any]:
        ev = event or {}
        raw_body = str(ev.get("body") or "")
        if (
            bool(ev.get("from_bot"))
            or BRIEF_ZERO_ESCALATION_PREFIX in raw_body
            or "[ESCALATION FROM BRIEF" in raw_body
        ):
            with self._lock:
                used = self._get_proactive_count_unlocked(date_key)
            return {
                "delivered": False,
                "status": "suppressed_escalation_loop",
                "kind": "escalate_zero",
                "quiet_hours": quiet,
                "budget_used": used,
                "budget_limit": limit,
            }

        formatted = build_brief_zero_escalation_message(escalation, event=ev)
        if not formatted.strip():
            with self._lock:
                used = self._get_proactive_count_unlocked(date_key)
            return {
                "delivered": False,
                "status": "suppressed_ignore",
                "kind": "escalate_zero",
                "quiet_hours": quiet,
                "budget_used": used,
                "budget_limit": limit,
            }

        with self._lock:
            used = self._get_proactive_count_unlocked(date_key)
            # Send top-level content (embeds=None, strip_push_preview=False) in a single atomic POST
            # so Discord physically pings <@ZERO_BOT_USER_ID> with exact markdown intact.
            sent = self._dispatch_discord(
                formatted,
                embeds=None,
                components=None,
                strip_push_preview=False,
            )
            if not sent:
                return {
                    "delivered": False,
                    "status": "send_failed",
                    "kind": "escalate_zero",
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }
            new_used = self._record_send_unlocked(
                date_key,
                now_ts,
                proactive=False,
                urgent=False,
                owner_initiated=True,
                overnight_bypass=False,
            )
            return {
                "delivered": True,
                "status": "dry_run" if self.config.dry_run and self._post_fn is None else "sent",
                "kind": "escalate_zero",
                "escalated_to": str(ZERO_BOT_USER_ID),
                "tag": tag,
                "quiet_hours": quiet,
                "budget_used": new_used,
                "budget_limit": limit,
                "content": formatted,
            }

    def deliver(
        self,
        response_text: str,
        *,
        tag: str = "",
        event: Mapping[str, Any] | None = None,
        owner_initiated: bool = False,
        urgent: bool = False,
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate delivery policy and either send, defer, or suppress `response_text`."""
        should_send, kind = should_deliver_response(response_text)
        date_key, now_ts = self._pt_date_key(now=now)
        quiet = self.is_quiet_hours(now=now_ts)
        limit = max(0, int(self.config.max_proactive_messages_per_day))

        if not should_send:
            with self._lock:
                used = self._get_proactive_count_unlocked(date_key)
            return {
                "delivered": False,
                "status": "suppressed_ignore",
                "kind": kind,
                "quiet_hours": quiet,
                "budget_used": used,
                "budget_limit": limit,
            }

        event_source = str((event or {}).get("source") or "").strip().lower()
        is_owner = bool(
            owner_initiated
            or (event_source == "discord" and bool((event or {}).get("trusted", True)))
            or (
                tag.strip() == "intake/discord/brief"
                and (event or {}).get("trusted") is not False
            )
        )
        # Untrusted external emails MUST NEVER bypass quiet hours via LLM output text.
        is_urgent = False if quiet else _is_response_urgent(response_text, urgent=urgent)

        react_emoji = parse_brief_react_directive(response_text)
        if react_emoji is not None:
            if not is_owner:
                with self._lock:
                    used = self._get_proactive_count_unlocked(date_key)
                return {
                    "delivered": False,
                    "status": "suppressed_untrusted_react",
                    "kind": "react",
                    "reaction": react_emoji,
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }
            return self._deliver_reaction(
                react_emoji,
                tag=tag,
                event=event,
                quiet=quiet,
                limit=limit,
                date_key=date_key,
                now_ts=now_ts,
            )

        escalation = parse_zero_escalation_payload(response_text)
        if escalation is not None:
            if not is_owner:
                with self._lock:
                    used = self._get_proactive_count_unlocked(date_key)
                return {
                    "delivered": False,
                    "status": "suppressed_untrusted_escalation",
                    "kind": "escalate_zero",
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }
            return self._deliver_zero_escalation(
                escalation,
                tag=tag,
                event=event,
                quiet=quiet,
                limit=limit,
                date_key=date_key,
                now_ts=now_ts,
            )

        sweep_cards = parse_morning_inbox_sweep_cards_payload(response_text)
        if sweep_cards is not None:
            return self._deliver_sweep_cards(
                sweep_cards,
                tag=tag,
                event=event,
                is_owner=is_owner,
                is_urgent=is_urgent,
                quiet=quiet,
                limit=limit,
                date_key=date_key,
                now_ts=now_ts,
            )

        formatted = _format_discord_message(response_text)

        with self._lock:
            used = self._get_proactive_count_unlocked(date_key)
            overnight_used = self._get_overnight_bypass_count_unlocked(date_key)
            overnight_limit = max(0, int(self.config.max_overnight_bypasses))
            bypass_granted = False
            bypass_reason = ""

            if quiet and not is_owner:
                eligible, bypass_reason = is_quiet_hours_bypass_eligible(
                    self.config,
                    tag=tag,
                    event=event,
                    now=now_ts,
                )
                if not eligible or overnight_used >= overnight_limit:
                    defer_reason = (
                        "quiet_hours_bypass_cap"
                        if eligible and overnight_used >= overnight_limit
                        else "quiet_hours"
                    )
                    items = self._load_deferred_unlocked()
                    deferred_thread_id = extract_gmail_thread_id(tag=tag, event=event)
                    items.append(
                        {
                            "id": uuid.uuid4().hex[:12],
                            "kind": kind,
                            "tag": tag,
                            "event_id": (event or {}).get("id"),
                            "source": event_source,
                            "sender": str((event or {}).get("sender") or ""),
                            "key": str((event or {}).get("key") or ""),
                            "external_id": str((event or {}).get("external_id") or ""),
                            "thread_id": deferred_thread_id or "",
                            "urgent": bool(is_urgent),
                            "content": formatted,
                            "queued_at": now_ts,
                            "queued_at_pt": _format_pt_timestamp(
                                now_ts, tz_name=self.config.timezone
                            ),
                            "reason": defer_reason,
                        }
                    )
                    self._save_deferred_unlocked(items)
                    return {
                        "delivered": False,
                        "status": "deferred_quiet_hours",
                        "kind": kind,
                        "quiet_hours": True,
                        "budget_used": used,
                        "budget_limit": limit,
                        "overnight_bypasses_used": overnight_used,
                        "overnight_bypasses_limit": overnight_limit,
                        "bypass_reason": defer_reason,
                    }
                bypass_granted = True

            is_proactive = not is_owner and not is_urgent and not bypass_granted
            if is_proactive and limit > 0 and used >= limit:
                return {
                    "delivered": False,
                    "status": "suppressed_budget",
                    "kind": kind,
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }

            display_text, next_step_labels = extract_brief_next_step_buttons(formatted)
            embed = build_brief_discord_embed(
                display_text,
                tag=tag,
                event=event,
                kind=kind,
                urgent=is_urgent,
                tz_name=self.config.timezone,
                now=now_ts,
            )
            components = build_brief_next_step_components(
                next_step_labels,
                tag=tag,
                event=event,
                formatted_text=display_text,
                kind=kind,
            )
            sent = self._dispatch_discord(
                display_text,
                embeds=[embed],
                components=components or None,
            )
            if not sent:
                return {
                    "delivered": False,
                    "status": "send_failed",
                    "kind": kind,
                    "quiet_hours": quiet,
                    "budget_used": used,
                    "budget_limit": limit,
                }

            record_overnight_bypass = bool(quiet and not is_owner and bypass_granted)
            new_used = self._record_send_unlocked(
                date_key,
                now_ts,
                proactive=is_proactive,
                urgent=is_urgent,
                owner_initiated=is_owner,
                overnight_bypass=record_overnight_bypass,
            )
            result: dict[str, Any] = {
                "delivered": True,
                "status": "dry_run" if self.config.dry_run and self._post_fn is None else "sent",
                "kind": kind,
                "quiet_hours": quiet,
                "budget_used": new_used,
                "budget_limit": limit,
                "content": display_text,
            }
            if record_overnight_bypass:
                result["overnight_bypasses_used"] = overnight_used + 1
                result["overnight_bypasses_limit"] = overnight_limit
                result["bypass_reason"] = bypass_reason
            return result

    def flush_deferred(self, now: float | datetime | None = None) -> dict[str, Any]:
        """Flush queued quiet-hours deliveries once outside quiet hours, honoring daily budget."""
        date_key, now_ts = self._pt_date_key(now=now)
        if self.is_quiet_hours(now=now_ts):
            with self._lock:
                pending = len(self._load_deferred_unlocked())
            return {
                "flushed": 0,
                "remaining": pending,
                "skipped": "quiet_hours",
            }

        limit = max(0, int(self.config.max_proactive_messages_per_day))
        flushed = 0
        failed = 0
        stopped_reason: str | None = None

        with self._lock:
            items = self._load_deferred_unlocked()
            if not items:
                return {"flushed": 0, "remaining": 0, "skipped": None}

            remaining: list[dict[str, Any]] = []
            used = self._get_proactive_count_unlocked(date_key)

            for idx, item in enumerate(items):
                if limit > 0 and used >= limit:
                    stopped_reason = "budget_exhausted"
                    remaining.extend(items[idx:])
                    break

                content = _wrap_urls_in_angles(
                    _replace_backtick_timestamps(str(item.get("content") or "").strip())
                )
                if not content:
                    continue
                display_text, next_step_labels = extract_brief_next_step_buttons(content)

                deferred_event: dict[str, Any] = {
                    "id": item.get("event_id"),
                    "source": item.get("source"),
                    "sender": item.get("sender"),
                    "key": item.get("key"),
                    "external_id": item.get("external_id"),
                    "thread_id": item.get("thread_id"),
                }
                item_tag = str(item.get("tag") or "")
                item_kind = str(item.get("kind") or "")
                embed = build_brief_discord_embed(
                    display_text,
                    tag=item_tag,
                    event=deferred_event,
                    kind=item_kind,
                    urgent=bool(item.get("urgent", False)),
                    tz_name=self.config.timezone,
                    now=now_ts,
                )
                components = build_brief_next_step_components(
                    next_step_labels,
                    tag=item_tag,
                    event=deferred_event,
                    formatted_text=display_text,
                    kind=item_kind,
                )
                if not self._dispatch_discord(
                    display_text,
                    embeds=[embed],
                    components=components or None,
                ):
                    failed += 1
                    stopped_reason = "send_failed"
                    remaining.extend(items[idx:])
                    break

                used = self._record_send_unlocked(
                    date_key,
                    now_ts,
                    proactive=True,
                    urgent=False,
                    owner_initiated=False,
                )
                flushed += 1

            self._save_deferred_unlocked(remaining)

        return {
            "flushed": flushed,
            "remaining": len(remaining),
            "failed": failed,
            "skipped": stopped_reason,
        }


def _archive_spool_file(
    src_path: Path,
    archive_dir: Path,
    *,
    suffix: str | None = None,
) -> Path:
    """Atomically move a processed spool file into `archive_dir` without overwriting."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    target_name = f"{src_path.stem}{suffix}" if suffix else src_path.name
    dst_path = archive_dir / target_name
    if dst_path.exists():
        stem = dst_path.stem
        ext = dst_path.suffix
        dst_path = archive_dir / f"{stem}.{int(time.time() * 1000)}.{uuid.uuid4().hex[:6]}{ext}"
    os.replace(src_path, dst_path)
    return dst_path


def _iter_pending_spool_files(pending_dir: Path) -> list[Path]:
    if not pending_dir.is_dir():
        return []
    return [
        entry
        for entry in sorted(pending_dir.iterdir(), key=lambda p: p.name)
        if entry.is_file()
        and not entry.name.startswith(".")
        and not entry.name.endswith(".tmp")
        and entry.suffix.lower() == ".json"
    ]


def drain_outbox_spool(
    outbox_pending_dir: Path | str,
    outbox_archive_dir: Path | str,
    delivery_gate: BriefDeliveryGate,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Drain `outbox/pending/*.json` via `BriefDeliveryGate` and archive processed files."""
    pending_dir = Path(outbox_pending_dir)
    archive_dir = Path(outbox_archive_dir)
    summary: dict[str, Any] = {
        "scanned": 0,
        "delivered": 0,
        "deferred": 0,
        "skipped": 0,
        "archived": 0,
        "errors": [],
    }
    for entry in _iter_pending_spool_files(pending_dir):
        summary["scanned"] += 1
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            summary["errors"].append(f"{entry.name}: malformed outbox JSON: {exc}")
            try:
                _archive_spool_file(entry, archive_dir, suffix=".invalid.json")
                summary["archived"] += 1
            except OSError as arch_exc:
                summary["errors"].append(f"{entry.name}: archive failed: {arch_exc}")
            continue

        if not isinstance(data, Mapping):
            summary["errors"].append(f"{entry.name}: outbox JSON root must be an object")
            try:
                _archive_spool_file(entry, archive_dir, suffix=".invalid.json")
                summary["archived"] += 1
            except OSError as arch_exc:
                summary["errors"].append(f"{entry.name}: archive failed: {arch_exc}")
            continue

        kind = str(data.get("kind") or "delivery").strip().lower() or "delivery"
        text = str(data.get("text") or "")
        tag = str(data.get("tag") or "").strip()
        urgent = bool(data.get("urgent", False))
        raw_event = data.get("event")
        event = dict(raw_event) if isinstance(raw_event, Mapping) else None

        if not text.strip():
            summary["skipped"] += 1
            try:
                _archive_spool_file(entry, archive_dir)
                summary["archived"] += 1
            except OSError as arch_exc:
                summary["errors"].append(f"{entry.name}: archive failed: {arch_exc}")
            continue

        try:
            if kind == "alert":
                formatted = _format_discord_message(text)
                display_text, _ = extract_brief_next_step_buttons(formatted)
                if not display_text:
                    summary["skipped"] += 1
                    _archive_spool_file(entry, archive_dir)
                    summary["archived"] += 1
                    continue
                alert_embed = build_brief_discord_embed(
                    display_text,
                    tag=tag or "internal/alert",
                    event=event,
                    kind="alert",
                    urgent=True,
                    tz_name=delivery_gate.config.timezone,
                    now=now,
                )
                if not delivery_gate._dispatch_discord(display_text, embeds=[alert_embed]):
                    summary["errors"].append(f"{entry.name}: alert dispatch failed")
                    continue
                summary["delivered"] += 1
                _archive_spool_file(entry, archive_dir)
                summary["archived"] += 1
            elif kind == "delivery":
                res = delivery_gate.deliver(
                    text,
                    tag=tag,
                    event=event,
                    urgent=urgent,
                    now=now,
                )
                status = str(res.get("status") or "")
                if res.get("delivered"):
                    summary["delivered"] += 1
                    _archive_spool_file(entry, archive_dir)
                    summary["archived"] += 1
                elif status == "deferred_quiet_hours":
                    summary["deferred"] += 1
                    _archive_spool_file(entry, archive_dir)
                    summary["archived"] += 1
                elif status in {
                    "suppressed_ignore",
                    "suppressed_budget",
                    "suppressed_untrusted_escalation",
                    "suppressed_escalation_loop",
                    "suppressed_untrusted_react",
                    "suppressed_missing_reaction_target",
                }:
                    summary["skipped"] += 1
                    _archive_spool_file(entry, archive_dir)
                    summary["archived"] += 1
                else:
                    summary["errors"].append(f"{entry.name}: {status or 'delivery_failed'}")
            else:
                summary["errors"].append(f"{entry.name}: unknown outbox kind {kind!r}")
                summary["skipped"] += 1
                _archive_spool_file(entry, archive_dir, suffix=".invalid.json")
                summary["archived"] += 1
        except Exception as exc:
            logger.exception("Failed draining outbox spool %s", entry.name)
            summary["errors"].append(f"{entry.name}: {exc}")

    return summary


def ingest_pending_receipts(
    receipts_pending_dir: Path | str,
    receipts_archive_dir: Path | str,
    queue: BriefQueue,
) -> dict[str, Any]:
    """Ingest `receipts/pending/*.json` into `BriefQueue` idempotently and archive."""
    pending_dir = Path(receipts_pending_dir)
    archive_dir = Path(receipts_archive_dir)
    summary: dict[str, Any] = {
        "scanned": 0,
        "enqueued": 0,
        "duplicates": 0,
        "archived": 0,
        "errors": [],
    }
    for entry in _iter_pending_spool_files(pending_dir):
        summary["scanned"] += 1
        try:
            data = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            summary["errors"].append(f"{entry.name}: malformed receipt JSON: {exc}")
            try:
                _archive_spool_file(entry, archive_dir, suffix=".invalid.json")
                summary["archived"] += 1
            except OSError as arch_exc:
                summary["errors"].append(f"{entry.name}: archive failed: {arch_exc}")
            continue

        if not isinstance(data, Mapping):
            summary["errors"].append(f"{entry.name}: receipt JSON root must be an object")
            try:
                _archive_spool_file(entry, archive_dir, suffix=".invalid.json")
                summary["archived"] += 1
            except OSError as arch_exc:
                summary["errors"].append(f"{entry.name}: archive failed: {arch_exc}")
            continue

        proposal_id = str(data.get("proposal_id") or "").strip()
        status = str(data.get("status") or "").strip()
        source = str(data.get("source") or "internal").strip() or "internal"
        key = str(
            data.get("key")
            or (f"gate-receipt:{proposal_id}" if proposal_id else entry.stem)
        ).strip()
        target_tag = str(data.get("target_tag") or "").strip() or "internal/gate-receipt"
        external_id = str(data.get("external_id") or "").strip()
        if not external_id:
            external_id = (
                f"gate-receipt:{proposal_id}:{status}"
                if proposal_id
                else f"gate-receipt:{entry.stem}"
            )
        sender = str(data.get("sender") or "brief-gate").strip() or "brief-gate"
        body = str(data.get("body") or "")
        if not body and data.get("payload") is not None:
            body = json.dumps(data.get("payload"), indent=2, sort_keys=True, ensure_ascii=False)
        raw_received_at = data.get("received_at")
        received_at = (
            float(raw_received_at)
            if isinstance(raw_received_at, (int, float))
            and not isinstance(raw_received_at, bool)
            else None
        )

        try:
            ev_id = queue.enqueue_event(
                source=source,
                key=key,
                target_tag=target_tag,
                external_id=external_id,
                sender=sender,
                body=body,
                received_at=received_at,
            )
            if ev_id is not None:
                summary["enqueued"] += 1
            else:
                summary["duplicates"] += 1
            _archive_spool_file(entry, archive_dir)
            summary["archived"] += 1
        except Exception as exc:
            logger.exception("Failed ingesting receipt spool %s", entry.name)
            summary["errors"].append(f"{entry.name}: {exc}")

    return summary


_MORNING_SWEEP_SYSTEM_PROMPT = """You are BRIEF's Morning Inbox Sweep summarizer.
Select ONLY safe-to-archive inbox threads from `candidates` (newsletters, automated notifications, promotions, routine receipts, already-handled updates).
NEVER include threads where `is_vip` is true, `is_allowlisted` is true, or the thread is a personal human message, school/family action item, pending reply, upcoming appointment/deadline, or unresolved order exception.
NEVER run tools, NEVER call `cli propose`, and NEVER stage any Decision Card.

Return ONLY a single JSON object (no surrounding prose) with this exact schema:
{
  "verdict": "INFORM",
  "type": "morning_inbox_sweep_cards",
  "cards": [
    {
      "kind": "newsletter",
      "thread_id": "<thread_id>",
      "title": "<Sender> — <Subject>",
      "bullets": [
        "<concise complete-sentence bullet summarizing actual newsletter content>",
        "<concise complete-sentence bullet summarizing actual newsletter content>"
      ]
    },
    {
      "kind": "low_signal_group",
      "title": "Morning Inbox Sweep — <N> Low-Signal Threads",
      "threads": [
        {
          "thread_id": "<thread_id>",
          "sender": "<Sender>",
          "subject": "<Subject>",
          "reason": "<short reason like promo, receipt, or notification>"
        }
      ]
    }
  ]
}

Rules:
- Break EACH newsletter into its own separate `"kind": "newsletter"` card with concise, complete-sentence plain-English bullet points summarizing the newsletter's actual content: use 2 to 4 bullets for short newsletters, and up to 6 to 8 bullets for longer multi-section newsletters (e.g., school or community digests) so all key sections, events, and dates are covered without cutting sentences off (use `body_text` when provided; never invent content, never include raw thread IDs, tables, or backtick timestamps).
- Preserve original scope, tense, and uncertainty or tentative qualifiers (`may`, `tentative`, `pending`, `under review`) verbatim in newsletter bullets without hardening hedged items into flat facts or treating syndicated or forwarded rewrites as independent confirmation.
- Group ALL remaining non-newsletter low-signal threads into ONE `"kind": "low_signal_group"` card (omit `"low_signal_group"` if there are none).
- If no threads are safe to archive, return `{"verdict": "IGNORE", "type": "morning_inbox_sweep_cards", "cards": []}`."""


class _BriefDaemonRouter(BriefRouter):
    """BriefRouter subclass appending interactive `#brief` guidance."""

    def build_system_prompt(self, tag: str) -> str:
        return append_brief_discord_interactive_guidance(
            super().build_system_prompt(tag),
            tag=tag,
        )


class BriefDaemonRunner:
    """Single-process or split-privilege coordinator running BRIEF ticks."""

    def __init__(
        self,
        config: BriefConfig,
        *,
        mode: str | None = None,
        queue: BriefQueue | None = None,
        cursors: CursorStore | None = None,
        gmail_watcher: GmailWatcher | None = None,
        calendar_watcher: CalendarWatcher | None = None,
        router: BriefRouter | None = None,
        delivery_gate: BriefDeliveryGate | None = None,
        approval_gate: BriefApprovalGate | None = None,
        watchdog_fn: Callable[..., dict[str, Any]] | None = None,
        now_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.mode = _resolve_mode(config, mode)
        effective_config = (
            config
            if config.runtime_mode == self.mode
            else replace(config, runtime_mode=self.mode)
        )
        self.config = effective_config
        self._now_fn = now_fn or time.time
        self._sleep_fn = sleep_fn or time.sleep

        self.queue: BriefQueue | None = None
        self.cursors: CursorStore | None = None
        self.gmail_watcher: GmailWatcher | None = None
        self.calendar_watcher: CalendarWatcher | None = None
        self.router: BriefRouter | None = None
        self.delivery_gate: BriefDeliveryGate | None = None
        self.approval_gate: BriefApprovalGate | None = None
        self._watchdog_fn: Callable[..., dict[str, Any]] | None = None

        if self.mode in {"all", "reader"}:
            self.queue = queue or BriefQueue(
                effective_config.db_path,
                allowlisted_senders=effective_config.allowlisted_emails,
            )
            self.queue.init_db()
            ensure_memory_scaffold(effective_config.memory_dir)

            self.cursors = cursors or CursorStore(effective_config.cursors_path)
            self.gmail_watcher = gmail_watcher or GmailWatcher(
                self.queue,
                self.cursors,
                effective_config,
                now_fn=self._now_fn,
                sleep_fn=self._sleep_fn,
            )
            self.calendar_watcher = calendar_watcher or CalendarWatcher(
                self.queue,
                self.cursors,
                effective_config,
                now_fn=self._now_fn,
                sleep_fn=self._sleep_fn,
            )
            if router is not None:
                if isinstance(router, BriefRouter) and not isinstance(router, _BriefDaemonRouter):
                    orig_build_prompt = router.build_system_prompt
                    router.build_system_prompt = (  # type: ignore[method-assign]
                        lambda tag, _orig=orig_build_prompt: append_brief_discord_interactive_guidance(
                            _orig(tag),
                            tag=tag,
                        )
                    )
                self.router = router
            else:
                harness = DryRunHarness() if effective_config.dry_run else None
                self.router = _BriefDaemonRouter(
                    effective_config,
                    queue=self.queue,
                    harness=harness,
                    now_fn=self._now_fn,
                )

        if self.mode in {"all", "gate"}:
            self.delivery_gate = delivery_gate or BriefDeliveryGate(
                effective_config,
                now_fn=self._now_fn,
            )
            if approval_gate is not None:
                self.approval_gate = approval_gate
            else:
                from tools.brief.gate import BriefApprovalGate

                gate_queue = self.queue if self.mode == "all" else None
                self.approval_gate = BriefApprovalGate(
                    effective_config,
                    queue=gate_queue,
                    now_fn=self._now_fn,
                )
            self._watchdog_fn = watchdog_fn or run_watchdog

        self._last_gmail_at: float | None = None
        self._last_calendar_at: float | None = None
        self._last_router_at: float | None = None
        self._last_watchdog_at: float | None = None
        self._last_morning_brief_date: str | None = None
        self._last_morning_inbox_sweep_date: str | None = None
        self._last_dated_reminders_date: str | None = None
        self._last_daily_review_date: str | None = None
        self._last_evening_radar_date: str | None = None
        self._last_marketing_sweep_date: str | None = None
        self._last_weekly_digest_date: str | None = None
        self._last_birthday_reminder_date: str | None = None
        self._last_social_review_week: str | None = None
        self._last_core_friends_month: str | None = None

    @staticmethod
    def _is_due(last_run: float | None, interval_seconds: float, now_ts: float) -> bool:
        if last_run is None:
            return True
        return (now_ts - last_run) >= max(0.0, float(interval_seconds))

    def _run_timers(self, now_ts: float) -> dict[str, int | None]:
        dt = _resolve_tz_datetime(now_ts, tz_name=self.config.timezone)
        date_str = dt.strftime("%Y-%m-%d")
        enqueued: dict[str, int | None] = {}
        cal_client = (
            getattr(self.calendar_watcher, "client", None)
            if self.calendar_watcher is not None
            else None
        )
        gmail_client = (
            getattr(self.gmail_watcher, "client", None)
            if self.gmail_watcher is not None
            else None
        )

        if dt.hour >= _MORNING_BRIEF_HOUR_PT and self._last_morning_brief_date != date_str:
            try:
                ev_id = enqueue_morning_brief(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    task_dir=self.config.task_dir,
                    personal_tasks_path=self.config.personal_tasks_path,
                    config=self.config,
                    calendar_client=cal_client,
                )
                self._last_morning_brief_date = date_str
                enqueued["morning_brief"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon morning_brief enqueue error")

        if (
            bool(getattr(self.config, "enable_morning_inbox_sweep", True))
            and dt.hour >= int(getattr(self.config, "morning_inbox_sweep_hour_pt", 7))
            and self._last_morning_inbox_sweep_date != date_str
        ):
            try:
                ev_id = enqueue_morning_inbox_sweep(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    config=self.config,
                    gmail_client=gmail_client,
                    lookback_days=int(
                        getattr(self.config, "morning_inbox_sweep_lookback_days", 7)
                    ),
                    max_messages=int(
                        getattr(self.config, "morning_inbox_sweep_max_messages", 30)
                    ),
                )
                self._last_morning_inbox_sweep_date = date_str
                enqueued["morning_inbox_sweep"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon morning_inbox_sweep enqueue error")

        reminders_path = getattr(self.config, "reminders_path", None)
        if (
            bool(getattr(self.config, "enable_dated_reminders", True))
            and reminders_path is not None
            and dt.hour >= int(getattr(self.config, "dated_reminders_hour_pt", 9))
            and self._last_dated_reminders_date != date_str
        ):
            try:
                ev_id = enqueue_dated_reminders(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    reminders_path=reminders_path,
                    state_dir=self.config.state_dir,
                    config=self.config,
                )
                self._last_dated_reminders_date = date_str
                enqueued["dated_reminders"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon dated_reminders enqueue error")

        if (
            self.config.enable_evening_radar
            and dt.hour >= self.config.evening_radar_hour_pt
            and self._last_evening_radar_date != date_str
        ):
            try:
                ev_id = enqueue_evening_radar(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    config=self.config,
                    calendar_client=cal_client,
                    gmail_client=gmail_client,
                    include_inbox=self.config.evening_radar_include_inbox,
                )
                self._last_evening_radar_date = date_str
                enqueued["evening_radar"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon evening_radar enqueue error")

        if dt.hour >= _DAILY_REVIEW_HOUR_PT and self._last_daily_review_date != date_str:
            try:
                gate_store_arg = (
                    _NO_GATE_STORE
                    if self.mode == "reader"
                    else getattr(self.approval_gate, "gate_store", None)
                )
                ev_id = enqueue_daily_review(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    task_dir=self.config.task_dir,
                    personal_tasks_path=self.config.personal_tasks_path,
                    gate_store=gate_store_arg,
                    config=self.config,
                    skip_if_empty=self.config.skip_empty_daily_review,
                )
                self._last_daily_review_date = date_str
                enqueued["daily_review"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon daily_review enqueue error")

        if (
            self.config.enable_marketing_sweep
            and dt.weekday() == self.config.marketing_sweep_weekday
            and dt.hour >= self.config.marketing_sweep_hour_pt
            and self._last_marketing_sweep_date != date_str
        ):
            try:
                ev_id = enqueue_marketing_sweep(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    config=self.config,
                    gmail_client=gmail_client,
                )
                self._last_marketing_sweep_date = date_str
                enqueued["marketing_sweep"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon marketing_sweep enqueue error")

        if (
            bool(getattr(self.config, "enable_weekly_digest", True))
            and dt.weekday() == int(getattr(self.config, "weekly_digest_weekday", 6))
            and dt.hour >= int(getattr(self.config, "weekly_digest_hour_pt", 20))
            and self._last_weekly_digest_date != date_str
        ):
            try:
                ev_id = enqueue_weekly_proactive_digest(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    config=self.config,
                    calendar_client=cal_client,
                    reminders_path=reminders_path,
                    birthdays_csv_path=getattr(self.config, "birthdays_csv_path", None),
                    friends_csv_path=getattr(self.config, "friends_csv_path", None),
                    lookahead_days=int(getattr(self.config, "weekly_digest_lookahead_days", 7)),
                    renewal_days=int(getattr(self.config, "weekly_digest_renewal_days", 30)),
                )
                self._last_weekly_digest_date = date_str
                enqueued["weekly_proactive_digest"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon weekly_proactive_digest enqueue error")

        friends_csv_path = getattr(self.config, "friends_csv_path", None)
        birthdays_csv_path = getattr(self.config, "birthdays_csv_path", None)
        bday_hour = int(getattr(self.config, "birthday_reminder_hour_pt", 7))
        bday_min = int(
            getattr(self.config, "birthday_reminder_minute_pt", 15 if bday_hour == 7 else 0)
        )
        if (
            bool(getattr(self.config, "enable_birthday_reminder", True))
            and (friends_csv_path is not None or birthdays_csv_path is not None)
            and (dt.hour, dt.minute) >= (bday_hour, bday_min)
            and self._last_birthday_reminder_date != date_str
        ):
            try:
                ev_id = enqueue_birthday_reminder(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    friends_csv_path=friends_csv_path,
                    birthdays_csv_path=birthdays_csv_path,
                    config=self.config,
                )
                self._last_birthday_reminder_date = date_str
                enqueued["birthday_reminder"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon birthday_reminder enqueue error")

        iso_year, iso_week, _ = dt.isocalendar()
        week_id = f"{iso_year}-W{iso_week:02d}"
        social_hour = int(getattr(self.config, "social_review_hour_pt", 20))
        social_min = int(
            getattr(self.config, "social_review_minute_pt", 30 if social_hour == 20 else 0)
        )
        if (
            bool(getattr(self.config, "enable_social_review", True))
            and friends_csv_path is not None
            and dt.weekday() == int(getattr(self.config, "social_review_weekday", 6))
            and (dt.hour, dt.minute) >= (social_hour, social_min)
            and self._last_social_review_week != week_id
        ):
            try:
                ev_id = enqueue_social_last_seen_review(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    friends_csv_path=friends_csv_path,
                    config=self.config,
                    calendar_client=cal_client,
                    lookback_days=int(getattr(self.config, "social_review_lookback_days", 7)),
                )
                self._last_social_review_week = week_id
                enqueued["social_last_seen_review"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon social_last_seen_review enqueue error")

        month_id = dt.strftime("%Y-%m")
        if (
            bool(getattr(self.config, "enable_core_friends_reminder", True))
            and friends_csv_path is not None
            and dt.day == int(getattr(self.config, "core_friends_day_of_month", 1))
            and dt.hour >= int(getattr(self.config, "core_friends_hour_pt", 9))
            and self._last_core_friends_month != month_id
        ):
            try:
                ev_id = enqueue_core_friends_reconnect(
                    self.queue,
                    now=now_ts,
                    tz_name=self.config.timezone,
                    friends_csv_path=friends_csv_path,
                    stale_weeks=int(getattr(self.config, "core_friends_stale_weeks", 8)),
                    config=self.config,
                )
                self._last_core_friends_month = month_id
                enqueued["core_friends_reconnect"] = ev_id
            except Exception:
                logger.exception("BRIEF daemon core_friends_reconnect enqueue error")

        return enqueued

    @staticmethod
    def _merge_gate_scan_results(
        accum: dict[str, Any],
        scan_res: Mapping[str, Any] | None,
    ) -> None:
        if not isinstance(scan_res, Mapping):
            return
        for key, value in scan_res.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                accum[key] = int(accum.get(key, 0)) + value
            elif isinstance(value, list):
                existing = accum.setdefault(key, [])
                if key.endswith("_ids"):
                    existing[:] = list(dict.fromkeys([*existing, *value]))
                else:
                    existing.extend(value)

    @staticmethod
    def _log_gate_scan_errors(scan_res: Mapping[str, Any] | None) -> None:
        if not isinstance(scan_res, Mapping):
            return
        for scan_err in scan_res.get("errors") or ():
            logger.warning("BRIEF approval gate scan error: %s", scan_err)

    def _resolve_outcome_event(self, outcome: Mapping[str, Any]) -> dict[str, Any]:
        ev_id = outcome.get("event_id")
        event_dict: dict[str, Any] = {
            "id": ev_id,
            "source": outcome.get("source"),
        }
        for key in (
            "key",
            "external_id",
            "thread_id",
            "sender",
            "trusted",
            "body",
            "imminent",
            "starts_within_minutes",
            "start",
            "starts_at",
            "start_ts",
        ):
            if key in outcome and outcome.get(key) is not None:
                event_dict[key] = outcome.get(key)

        needs_lookup = (
            ev_id is not None
            and (
                "sender" not in event_dict
                or "trusted" not in event_dict
                or "key" not in event_dict
                or "external_id" not in event_dict
                or (
                    str(event_dict.get("source") or "").strip().lower() in {"calendar", "discord"}
                    and "body" not in event_dict
                )
            )
        )
        if needs_lookup:
            row: Mapping[str, Any] | None = None
            if hasattr(self.queue, "get_event"):
                try:
                    row = self.queue.get_event(int(ev_id))
                except Exception:  # noqa: BLE001
                    row = None
            elif hasattr(self.queue, "_tx"):
                try:
                    with self.queue._tx() as conn:
                        fetched = conn.execute(
                            "SELECT id, source, key, external_id, sender, trusted, body FROM events WHERE id = ?",
                            (int(ev_id),),
                        ).fetchone()
                    if fetched is not None:
                        row = {
                            "id": fetched["id"],
                            "source": fetched["source"],
                            "key": fetched["key"],
                            "external_id": fetched["external_id"],
                            "sender": fetched["sender"],
                            "trusted": bool(fetched["trusted"]),
                            "body": fetched["body"],
                        }
                except Exception:  # noqa: BLE001
                    row = None
            if isinstance(row, Mapping):
                for key in ("source", "key", "external_id", "sender", "trusted", "body"):
                    if key not in event_dict and row.get(key) is not None:
                        event_dict[key] = row.get(key)
        return event_dict

    def _peek_next_pending_event_tag(self, now_ts: float) -> str | None:
        if self.queue is None or not hasattr(self.queue, "_tx"):
            return None
        try:
            with self.queue._tx() as conn:
                row = conn.execute(
                    """
                    SELECT target_tag
                    FROM events
                    WHERE status = 'pending'
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                    ORDER BY received_at ASC, id ASC
                    LIMIT 1
                    """,
                    (now_ts,),
                ).fetchone()
            return str(row["target_tag"] or "").strip() if row is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _requeue_claimed_event(self, event_id: int, now_ts: float) -> None:
        if self.queue is None or not hasattr(self.queue, "_tx"):
            return
        with self.queue._tx() as conn:
            conn.execute(
                """
                UPDATE events
                SET status = 'pending',
                    claimed_at = NULL,
                    attempts = MAX(0, attempts - 1),
                    updated_at = ?
                WHERE id = ?
                """,
                (now_ts, event_id),
            )

    @staticmethod
    def _validate_llm_morning_sweep_cards(
        raw_text: str,
        payload: Mapping[str, Any],
    ) -> list[dict[str, Any]] | None:
        text = str(raw_text or "").strip()
        if not text:
            return None
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3 and lines[-1].strip().startswith("```"):
                text = "\n".join(lines[1:-1]).strip()
        start = text.find("{")
        end = text.rfind("}") + 1
        if start == -1 or end <= start:
            return None
        try:
            parsed = json.loads(text[start:end])
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(parsed, Mapping):
            return None

        verdict = str(parsed.get("verdict") or "INFORM").strip().upper()
        if verdict in {"IGNORE", "NO_REPLY", "[NO_REPLY]", "NONE", "SILENT"}:
            return []

        raw_cards = parsed.get("cards")
        if not isinstance(raw_cards, list):
            return None

        candidates_by_tid: dict[str, Mapping[str, Any]] = {}
        for cand in payload.get("candidates") or ():
            if not isinstance(cand, Mapping):
                continue
            tid = _normalize_gmail_thread_id(cand.get("thread_id"))
            if tid is not None:
                candidates_by_tid[tid] = cand

        nl_contents = payload.get("newsletter_contents") or {}
        if not isinstance(nl_contents, Mapping):
            nl_contents = {}

        seen_tids: set[str] = set()
        cards: list[dict[str, Any]] = []
        low_signal_threads: list[dict[str, str]] = []

        for raw_card in raw_cards:
            if not isinstance(raw_card, Mapping):
                continue
            kind = str(raw_card.get("kind") or "").strip().lower()
            if kind == "newsletter":
                tid = _normalize_gmail_thread_id(raw_card.get("thread_id"))
                cand = candidates_by_tid.get(tid) if tid is not None else None
                if tid is None or cand is None or tid in seen_tids:
                    continue
                if cand.get("is_vip") or cand.get("is_allowlisted"):
                    continue
                seen_tids.add(tid)

                sender = " ".join(str(cand.get("sender") or "(unknown)").split()).strip()
                subject = " ".join(str(cand.get("subject") or "(no subject)").split()).strip()
                raw_bullets = raw_card.get("bullets")
                bullets: list[str] = []
                if isinstance(raw_bullets, list):
                    for item in raw_bullets:
                        cleaned = " ".join(str(item or "").lstrip("-*• ").split()).strip()
                        if cleaned:
                            bullets.append(_truncate_embed_text(cleaned, 300))
                        if len(bullets) >= 8:
                            break
                if not bullets:
                    body_src = str(nl_contents.get(tid) or cand.get("snippet") or "").strip()
                    bullets = extract_newsletter_summary_bullets(
                        body_src,
                        snippet=str(cand.get("snippet") or ""),
                        subject=subject,
                        max_bullets=resolve_newsletter_max_bullets(body_src),
                    )
                title = " ".join(str(raw_card.get("title") or "").split()).strip()
                if not title:
                    title = (
                        subject
                        if sender.casefold() in subject.casefold()
                        else f"{sender} — {subject}"
                    )
                bullets, description = format_newsletter_card_description(
                    bullets,
                    subject=subject,
                )
                cards.append(
                    {
                        "kind": "newsletter",
                        "title": _truncate_embed_text(title, 200),
                        "description": description,
                        "bullets": bullets,
                        "thread_id": tid,
                        "sender": sender,
                        "subject": subject,
                        "action_label": "Archive",
                    }
                )
            elif kind == "low_signal_group":
                raw_threads = raw_card.get("threads")
                if isinstance(raw_threads, list):
                    entries = raw_threads
                elif isinstance(raw_card.get("thread_ids"), list):
                    entries = list(raw_card.get("thread_ids") or ())
                else:
                    entries = []
                for entry in entries:
                    if isinstance(entry, Mapping):
                        tid = _normalize_gmail_thread_id(entry.get("thread_id"))
                        reason = " ".join(str(entry.get("reason") or "").split()).strip()
                    else:
                        tid = _normalize_gmail_thread_id(entry)
                        reason = ""
                    cand = candidates_by_tid.get(tid) if tid is not None else None
                    if tid is None or cand is None or tid in seen_tids:
                        continue
                    if cand.get("is_vip") or cand.get("is_allowlisted"):
                        continue
                    seen_tids.add(tid)
                    sender = " ".join(str(cand.get("sender") or "(unknown)").split()).strip()
                    subject = " ".join(str(cand.get("subject") or "(no subject)").split()).strip()
                    low_signal_threads.append(
                        {
                            "thread_id": tid,
                            "sender": sender,
                            "subject": subject,
                            "reason": reason,
                        }
                    )

        if low_signal_threads:
            lines = [
                f"- **{item['sender']}** — {item['subject']}"
                + (f" ({item['reason']})" if item["reason"] else "")
                for item in low_signal_threads
            ]
            count = len(low_signal_threads)
            noun = "Thread" if count == 1 else "Threads"
            group_card: dict[str, Any] = {
                "kind": "low_signal_group",
                "title": f"Morning Inbox Sweep — {count} Low-Signal {noun}",
                "description": "\n".join(lines),
                "thread_ids": [item["thread_id"] for item in low_signal_threads],
                "threads": low_signal_threads,
                "action_label": "Archive" if count == 1 else f"Archive all {count}",
            }
            if count == 1:
                group_card["thread_id"] = low_signal_threads[0]["thread_id"]
            cards.append(group_card)

        return cards

    def _write_morning_sweep_memory(
        self,
        cards: Sequence[Mapping[str, Any]],
        *,
        date_str: str,
    ) -> None:
        if not cards:
            return
        mem_path = (self.config.memory_dir / "timer" / "morning-inbox-sweep.md").resolve()
        mem_root = self.config.memory_dir.resolve()
        if not mem_path.is_relative_to(mem_root):
            return
        lines = [
            f"# Morning Inbox Sweep ({date_str or 'latest'})",
            "",
            "Archive candidates surfaced on `#brief` cards:",
        ]
        for card in cards:
            kind = str(card.get("kind") or "")
            if kind == "newsletter":
                tid = str(card.get("thread_id") or "").strip()
                sender = str(card.get("sender") or "").strip()
                subject = str(card.get("subject") or "").strip()
                lines.append(f"- [newsletter] `{tid}` | {sender} — {subject}")
            elif kind == "low_signal_group":
                for item in card.get("threads") or ():
                    if not isinstance(item, Mapping):
                        continue
                    tid = str(item.get("thread_id") or "").strip()
                    sender = str(item.get("sender") or "").strip()
                    subject = str(item.get("subject") or "").strip()
                    lines.append(f"- [low_signal] `{tid}` | {sender} — {subject}")
        mem_path.parent.mkdir(parents=True, exist_ok=True)
        mem_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _process_morning_inbox_sweep_event(
        self,
        event: Mapping[str, Any],
        *,
        now_ts: float,
    ) -> dict[str, Any]:
        assert self.queue is not None
        assert self.router is not None
        event_id = int(event["id"])
        tag = str(event.get("target_tag") or "timer/morning-inbox-sweep").strip()
        source = str(event.get("source") or "timer").strip()

        try:
            payload = json.loads(str(event.get("body") or "{}"))
            if not isinstance(payload, Mapping):
                payload = {}

            cards: list[dict[str, Any]] | None = None
            if not isinstance(self.router.harness, DryRunHarness):
                nl_contents = payload.get("newsletter_contents") or {}
                if not isinstance(nl_contents, Mapping):
                    nl_contents = {}
                compact_candidates = []
                for cand in payload.get("candidates") or ():
                    if not isinstance(cand, Mapping):
                        continue
                    tid = str(cand.get("thread_id") or "").strip()
                    entry = dict(cand)
                    if tid and nl_contents.get(tid):
                        entry["body_text"] = str(nl_contents[tid])[:10000]
                    compact_candidates.append(entry)
                user_prompt = json.dumps(
                    {
                        "date": payload.get("date"),
                        "candidates": compact_candidates,
                    },
                    ensure_ascii=False,
                )
                conv_id: str | None = None
                try:
                    conv_id, raw_reply = self.router.harness.start_session(
                        _MORNING_SWEEP_SYSTEM_PROMPT,
                        user_prompt,
                        model=self.router.select_model(tag),
                    )
                    cards = self._validate_llm_morning_sweep_cards(raw_reply, payload)
                except Exception:
                    logger.warning(
                        "Morning Inbox Sweep LLM summarization failed; falling back to deterministic cards",
                        exc_info=True,
                    )
                    cards = None
                finally:
                    if conv_id:
                        with contextlib.suppress(Exception):
                            self.router.harness.close_session(conv_id)

            if cards is None:
                cards = build_morning_inbox_sweep_cards(payload, config=self.config)

            self._write_morning_sweep_memory(
                cards,
                date_str=str(payload.get("date") or ""),
            )
            response_text = (
                "[NO_REPLY]"
                if not cards
                else json.dumps(
                    {
                        "verdict": "INFORM",
                        "type": "morning_inbox_sweep_cards",
                        "cards": cards,
                    },
                    ensure_ascii=False,
                )
            )
            self.queue.mark_done(event_id, now=now_ts)
            return {
                "event_id": event_id,
                "source": source,
                "tag": tag,
                "status": "done",
                "response": response_text,
            }
        except Exception as exc:  # noqa: BLE001
            outcome = self.queue.mark_failed_or_retry(
                event_id,
                str(exc),
                max_retries=self.config.max_retries,
                now=now_ts,
            )
            return {
                "event_id": event_id,
                "source": source,
                "tag": tag,
                "status": outcome or "failed",
                "error": str(exc),
            }

    def _drain_next_router_outcome(self, now_ts: float) -> dict[str, Any] | None:
        assert self.router is not None
        if (
            self.queue is not None
            and isinstance(self.router, BriefRouter)
            and self._peek_next_pending_event_tag(now_ts) == "timer/morning-inbox-sweep"
        ):
            claimed = self.queue.claim_next_event(now=now_ts)
            if claimed is not None:
                if str(claimed.get("target_tag") or "").strip() == "timer/morning-inbox-sweep":
                    return self._process_morning_inbox_sweep_event(claimed, now_ts=now_ts)
                self._requeue_claimed_event(int(claimed["id"]), now_ts)
        return self.router.process_one(now=now_ts)

    def _run_reader_tick(self, now_ts: float) -> dict[str, Any]:
        assert self.queue is not None
        assert self.gmail_watcher is not None
        assert self.calendar_watcher is not None
        assert self.router is not None

        errors: dict[str, str] = {}
        summary: dict[str, Any] = {
            "timestamp": now_ts,
            "timestamp_pt": _format_pt_timestamp(now_ts, tz_name=self.config.timezone),
            "mode": self.mode,
            "paused": False,
            "receipts": None,
            "timers": None,
            "gmail": None,
            "calendar": None,
            "flushed": None,
            "outbox": None,
            "gate": None,
            "routed": 0,
            "delivered": 0,
            "spooled": 0,
            "outcomes": [],
            "watchdog": None,
            "errors": errors,
        }

        try:
            summary["receipts"] = ingest_pending_receipts(
                self.config.receipts_pending_dir,
                self.config.receipts_archive_dir,
                self.queue,
            )
        except Exception as exc:
            logger.exception("ingest_pending_receipts failed")
            errors["receipts"] = str(exc)

        summary["timers"] = self._run_timers(now_ts)

        if self._is_due(self._last_gmail_at, self.config.gmail_interval_seconds, now_ts):
            self._last_gmail_at = now_ts
            try:
                summary["gmail"] = self.gmail_watcher.poll_once()
            except Exception as exc:
                logger.exception("GmailWatcher.poll_once failed")
                errors["gmail"] = str(exc)

        if self._is_due(self._last_calendar_at, self.config.calendar_interval_seconds, now_ts):
            self._last_calendar_at = now_ts
            try:
                summary["calendar"] = self.calendar_watcher.poll_once()
            except Exception as exc:
                logger.exception("CalendarWatcher.poll_once failed")
                errors["calendar"] = str(exc)

        if self._is_due(self._last_router_at, self.config.router_interval_seconds, now_ts):
            self._last_router_at = now_ts
            outcomes: list[dict[str, Any]] = []
            spooled_count = 0
            for _ in range(_MAX_ROUTER_DRAIN_PER_TICK):
                try:
                    outcome = self._drain_next_router_outcome(now_ts)
                except Exception as exc:
                    logger.exception("BriefRouter.process_one failed")
                    errors["router"] = str(exc)
                    break

                if outcome is None:
                    break

                spool_res: dict[str, Any] | None = None
                if outcome.get("status") == "done":
                    response_text = str(outcome.get("response") or "")
                    should_send, kind = should_deliver_response(response_text)
                    if should_send:
                        try:
                            event_ctx = self._resolve_outcome_event(outcome)
                            spool_path = write_outbox_spool_atomic(
                                self.config.outbox_pending_dir,
                                text=response_text,
                                kind="delivery",
                                tag=str(outcome.get("tag") or ""),
                                event=event_ctx,
                                now=now_ts,
                            )
                            spooled_count += 1
                            spool_res = {
                                "spooled": True,
                                "kind": kind,
                                "path": str(spool_path),
                            }
                        except Exception as exc:
                            logger.exception("Failed to spool BRIEF outbox delivery")
                            errors["outbox_spool"] = str(exc)
                            spool_res = {
                                "spooled": False,
                                "kind": kind,
                                "error": str(exc),
                            }
                    else:
                        spool_res = {"spooled": False, "kind": kind}

                outcomes.append(
                    {
                        **outcome,
                        "delivery": None,
                        "outbox_spool": spool_res,
                    }
                )

            summary["routed"] = len(outcomes)
            summary["spooled"] = spooled_count
            summary["outcomes"] = outcomes

        try:
            touch_heartbeat(self.config.heartbeats_dir, "reader", now=now_ts)
        except Exception as exc:
            logger.exception("touch_heartbeat('reader') failed")
            errors["heartbeat"] = str(exc)

        return summary

    def _run_gate_tick(self, now_ts: float, now: float | None) -> dict[str, Any]:
        assert self.delivery_gate is not None
        assert self.approval_gate is not None
        assert self._watchdog_fn is not None

        errors: dict[str, str] = {}
        summary: dict[str, Any] = {
            "timestamp": now_ts,
            "timestamp_pt": _format_pt_timestamp(now_ts, tz_name=self.config.timezone),
            "mode": self.mode,
            "paused": False,
            "timers": None,
            "gmail": None,
            "calendar": None,
            "flushed": None,
            "outbox": None,
            "gate": None,
            "routed": 0,
            "delivered": 0,
            "outcomes": [],
            "watchdog": None,
            "errors": errors,
        }

        try:
            summary["flushed"] = self.delivery_gate.flush_deferred(now=now_ts)
        except Exception as exc:
            logger.exception("DeliveryGate.flush_deferred failed")
            errors["flush_deferred"] = str(exc)

        try:
            outbox_res = drain_outbox_spool(
                self.config.outbox_pending_dir,
                self.config.outbox_archive_dir,
                self.delivery_gate,
                now=now_ts,
            )
            summary["outbox"] = outbox_res
            summary["delivered"] = int(outbox_res.get("delivered", 0))
        except Exception as exc:
            logger.exception("drain_outbox_spool failed")
            errors["outbox"] = str(exc)

        gate_scan_accum: dict[str, Any] = {
            "scanned": 0,
            "staged": 0,
            "skipped_existing": 0,
            "rejected": 0,
            "expired": 0,
            "deferred_quiet_hours": 0,
            "deferred_budget": 0,
            "staged_ids": [],
            "rejected_ids": [],
            "expired_ids": [],
            "errors": [],
        }
        try:
            expired_ids = self.approval_gate.expire_stale_proposals(now=now_ts)
            scan_res = self.approval_gate.scan_pending_proposals(now=now_ts)
            self._log_gate_scan_errors(scan_res)
            self._merge_gate_scan_results(gate_scan_accum, scan_res)
            summary["gate"] = {
                **gate_scan_accum,
                "expired_staged_ids": expired_ids,
                "expired_ids": list(
                    dict.fromkeys([*expired_ids, *gate_scan_accum.get("expired_ids", [])])
                ),
                "expired": len(expired_ids) + int(gate_scan_accum.get("expired", 0)),
            }
        except Exception as exc:
            logger.exception("BriefApprovalGate tick failed")
            errors["gate"] = str(exc)

        try:
            touch_heartbeat(self.config.heartbeats_dir, "gate", now=now_ts)
        except Exception as exc:
            logger.exception("touch_heartbeat('gate') failed")
            errors["heartbeat"] = str(exc)

        if self._is_due(self._last_watchdog_at, _WATCHDOG_INTERVAL_SECONDS, now_ts):
            watchdog_now_ts = float(self._now_fn()) if now is None else now_ts
            self._last_watchdog_at = watchdog_now_ts
            try:
                summary["watchdog"] = self._watchdog_fn(
                    self.config,
                    None,
                    dry_run=self.config.dry_run,
                    now=watchdog_now_ts,
                )
            except Exception as exc:
                logger.exception("Watchdog check failed")
                errors["watchdog"] = str(exc)

        return summary

    def run_tick(self, now: float | None = None) -> dict[str, Any]:
        """Execute one scheduled daemon tick according to `self.mode` ('all' | 'reader' | 'gate')."""
        now_ts = float(self._now_fn() if now is None else now)

        if is_kill_switch_active(self.config):
            return {
                "timestamp": now_ts,
                "timestamp_pt": _format_pt_timestamp(now_ts, tz_name=self.config.timezone),
                "mode": self.mode,
                "paused": True,
                "reason": "kill_switch_active",
                "routed": 0,
                "delivered": 0,
                "errors": {},
            }

        if self.mode == "reader":
            return self._run_reader_tick(now_ts)
        if self.mode == "gate":
            return self._run_gate_tick(now_ts, now)

        assert self.gmail_watcher is not None
        assert self.calendar_watcher is not None
        assert self.delivery_gate is not None
        assert self.router is not None
        assert self.approval_gate is not None
        assert self._watchdog_fn is not None

        errors: dict[str, str] = {}
        summary: dict[str, Any] = {
            "timestamp": now_ts,
            "timestamp_pt": _format_pt_timestamp(now_ts, tz_name=self.config.timezone),
            "mode": self.mode,
            "paused": False,
            "timers": self._run_timers(now_ts),
            "gmail": None,
            "calendar": None,
            "flushed": None,
            "gate": None,
            "routed": 0,
            "delivered": 0,
            "outcomes": [],
            "watchdog": None,
            "errors": errors,
        }

        if self._is_due(self._last_gmail_at, self.config.gmail_interval_seconds, now_ts):
            self._last_gmail_at = now_ts
            try:
                summary["gmail"] = self.gmail_watcher.poll_once()
            except Exception as exc:
                logger.exception("GmailWatcher.poll_once failed")
                errors["gmail"] = str(exc)

        if self._is_due(self._last_calendar_at, self.config.calendar_interval_seconds, now_ts):
            self._last_calendar_at = now_ts
            try:
                summary["calendar"] = self.calendar_watcher.poll_once()
            except Exception as exc:
                logger.exception("CalendarWatcher.poll_once failed")
                errors["calendar"] = str(exc)

        if self._is_due(self._last_router_at, self.config.router_interval_seconds, now_ts):
            self._last_router_at = now_ts
            try:
                summary["flushed"] = self.delivery_gate.flush_deferred(now=now_ts)
            except Exception as exc:
                logger.exception("DeliveryGate.flush_deferred failed")
                errors["flush_deferred"] = str(exc)

            outcomes: list[dict[str, Any]] = []
            delivered_count = 0
            gate_scan_accum: dict[str, Any] = {
                "scanned": 0,
                "staged": 0,
                "skipped_existing": 0,
                "rejected": 0,
                "expired": 0,
                "deferred_quiet_hours": 0,
                "deferred_budget": 0,
                "staged_ids": [],
                "rejected_ids": [],
                "expired_ids": [],
                "errors": [],
            }
            for _ in range(_MAX_ROUTER_DRAIN_PER_TICK):
                try:
                    outcome = self._drain_next_router_outcome(now_ts)
                except Exception as exc:
                    logger.exception("BriefRouter.process_one failed")
                    errors["router"] = str(exc)
                    break

                if outcome is None:
                    break

                delivery_res: dict[str, Any] | None = None
                if outcome.get("status") == "done":
                    try:
                        event_ctx = self._resolve_outcome_event(outcome)
                        delivery_res = self.delivery_gate.deliver(
                            str(outcome.get("response") or ""),
                            tag=str(outcome.get("tag") or ""),
                            event=event_ctx,
                            now=now_ts,
                        )
                        if delivery_res.get("delivered"):
                            delivered_count += 1
                    except Exception as exc:
                        logger.exception("BriefDeliveryGate.deliver failed")
                        errors["delivery_gate"] = str(exc)

                    try:
                        immediate_scan = self.approval_gate.scan_pending_proposals(now=now_ts)
                        self._log_gate_scan_errors(immediate_scan)
                        self._merge_gate_scan_results(gate_scan_accum, immediate_scan)
                    except Exception as exc:
                        logger.exception("BriefApprovalGate.scan_pending_proposals failed")
                        errors["gate"] = str(exc)

                outcomes.append(
                    {
                        **outcome,
                        "delivery": delivery_res,
                    }
                )

            summary["routed"] = len(outcomes)
            summary["delivered"] = delivered_count
            summary["outcomes"] = outcomes

            try:
                expired_ids = self.approval_gate.expire_stale_proposals(now=now_ts)
                scan_res = self.approval_gate.scan_pending_proposals(now=now_ts)
                self._log_gate_scan_errors(scan_res)
                self._merge_gate_scan_results(gate_scan_accum, scan_res)
                touch_heartbeat(self.config.heartbeats_dir, "gate", now=now_ts)
                summary["gate"] = {
                    **gate_scan_accum,
                    "expired_staged_ids": expired_ids,
                    "expired_ids": list(
                        dict.fromkeys([*expired_ids, *gate_scan_accum.get("expired_ids", [])])
                    ),
                    "expired": len(expired_ids) + int(gate_scan_accum.get("expired", 0)),
                }
            except Exception as exc:
                logger.exception("BriefApprovalGate tick failed")
                errors["gate"] = str(exc)

        if self._is_due(self._last_watchdog_at, _WATCHDOG_INTERVAL_SECONDS, now_ts):
            watchdog_now_ts = float(self._now_fn()) if now is None else now_ts
            self._last_watchdog_at = watchdog_now_ts
            try:
                summary["watchdog"] = self._watchdog_fn(
                    self.config,
                    self.queue,
                    dry_run=self.config.dry_run,
                    now=watchdog_now_ts,
                )
            except Exception as exc:
                logger.exception("Watchdog check failed")
                errors["watchdog"] = str(exc)

        return summary


def _is_daemon_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        status_path = Path(f"/proc/{pid}/status")
        if cmdline_path.exists() and status_path.exists():
            cmdline = cmdline_path.read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", errors="ignore"
            )
            tgid_lines = [
                line.split()[1]
                for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.startswith("Tgid:") and len(line.split()) >= 2
            ]
            if (tgid_lines and int(tgid_lines[0]) != pid) or "daemon" not in cmdline:
                return False
        return True
    except (OSError, ProcessLookupError, ValueError):
        return False


def _extract_cli_mode(tokens: Sequence[str]) -> str | None:
    for idx, tok in enumerate(tokens):
        if tok == "--mode" and idx + 1 < len(tokens):
            candidate = str(tokens[idx + 1]).strip().lower()
            return candidate if candidate in VALID_RUNTIME_MODES else None
        if tok.startswith("--mode="):
            candidate = tok.split("=", 1)[1].strip().lower()
            return candidate if candidate in VALID_RUNTIME_MODES else None
    return None


def _read_pid_file_int(path: Path) -> int | None:
    if not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8").strip()
        return int(content) if content.isdigit() else None
    except OSError:
        return None


def _find_mode_daemon_pids(
    cfg: BriefConfig,
    mode: str,
    *,
    proc_root: str | Path = "/proc",
) -> list[int]:
    live_pids = find_live_daemon_pids(
        script_name="daemon.py",
        subcommands=("run",),
        proc_root=proc_root,
    )
    if not live_pids:
        return []

    proc_path = Path(proc_root)
    other_mode_lock_pids: set[int] = set()
    for other_mode in VALID_RUNTIME_MODES:
        if other_mode == mode:
            continue
        other_lock = lock_file_path(cfg, mode=other_mode)
        if is_lock_held(other_lock):
            other_pid = _read_pid_file_int(other_lock)
            if other_pid is not None:
                other_mode_lock_pids.add(other_pid)

    this_known_pids = {
        pid
        for pid in (
            _read_pid_file_int(pid_file_path(cfg, mode=mode)),
            _read_pid_file_int(lock_file_path(cfg, mode=mode)),
        )
        if pid is not None
    }

    matched: list[int] = []
    for pid in live_pids:
        cmdline_file = proc_path / str(pid) / "cmdline"
        try:
            raw = cmdline_file.read_bytes()
        except OSError:
            continue
        tokens = [t.decode("utf-8", errors="replace") for t in raw.split(b"\x00") if t]
        cli_mode = _extract_cli_mode(tokens)
        if cli_mode is not None:
            if cli_mode == mode:
                matched.append(pid)
        elif mode == "all":
            if pid not in other_mode_lock_pids:
                matched.append(pid)
        elif pid in this_known_pids:
            matched.append(pid)
    return matched


def _terminate_pids(
    pids: Sequence[int],
    *,
    keep_pid: int | None = None,
    proc_root: str | Path = "/proc",
) -> list[int]:
    my_pid = os.getpid()
    to_kill = [p for p in pids if p != keep_pid and p != my_pid]
    if not to_kill:
        return []

    is_real_proc = str(proc_root) == "/proc"
    terminated: list[int] = []
    for pid in to_kill:
        try:
            os.kill(pid, signal.SIGTERM)
            terminated.append(pid)
        except ProcessLookupError:
            if not is_real_proc:
                terminated.append(pid)
        except OSError:
            pass

    if not is_real_proc:
        return terminated

    remaining = set(terminated)
    for _ in range(10):
        if not remaining:
            break
        time.sleep(0.05)
        for pid in list(remaining):
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, OSError):
                remaining.discard(pid)

    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass

    return terminated


def get_daemon_pid(
    cfg: BriefConfig | None = None,
    *,
    mode: str | None = None,
    state_dir: Path | str | None = None,
    proc_root: str | Path = "/proc",
) -> int | None:
    """Return the live BRIEF daemon PID if running, reconciling or cleaning stale PID files."""
    resolved = _resolve_cfg(cfg, state_dir=state_dir)
    resolved_mode = _resolve_mode(resolved, mode)
    pid_file = pid_file_path(resolved, mode=resolved_mode)
    lock_path = lock_file_path(resolved, mode=resolved_mode)
    live_pids = _find_mode_daemon_pids(resolved, resolved_mode, proc_root=proc_root)

    recorded_pid = _read_pid_file_int(pid_file)
    if recorded_pid is not None and recorded_pid in live_pids:
        return recorded_pid

    if live_pids:
        lock_pid = _read_pid_file_int(lock_path)
        chosen_pid = lock_pid if lock_pid is not None and lock_pid in live_pids else live_pids[0]
        try:
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(f"{chosen_pid}\n", encoding="utf-8")
        except OSError:
            pass
        return chosen_pid

    with contextlib.suppress(OSError):
        pid_file.unlink(missing_ok=True)
    return None


def get_daemon_status(
    cfg: BriefConfig | None = None,
    *,
    mode: str | None = None,
    state_dir: Path | str | None = None,
    proc_root: str | Path = "/proc",
) -> dict[str, Any]:
    """Return status metadata for the BRIEF background daemon."""
    resolved = _resolve_cfg(cfg, state_dir=state_dir)
    resolved_mode = _resolve_mode(resolved, mode)
    pid = get_daemon_pid(resolved, mode=resolved_mode, proc_root=proc_root)
    lock_path = lock_file_path(resolved, mode=resolved_mode)
    pid_path = pid_file_path(resolved, mode=resolved_mode)
    log_path = log_file_path(resolved, mode=resolved_mode)
    return {
        "mode": resolved_mode,
        "running": pid is not None,
        "pid": pid,
        "lock_held": is_lock_held(lock_path),
        "pid_file": str(pid_path),
        "lock_file": str(lock_path),
        "log_file": str(log_path),
        "state_dir": str(resolved.state_dir),
        "kill_switch_active": is_kill_switch_active(resolved),
        "dry_run": bool(resolved.dry_run),
        "quiet_hours": is_quiet_hours(resolved),
    }


def start_daemon_background(
    cfg: BriefConfig | None = None,
    *,
    mode: str | None = None,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
) -> bool:
    """Start the singleton BRIEF daemon in a detached background process."""
    resolved = _resolve_cfg(
        cfg,
        config_path=config_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
    )
    resolved_mode = _resolve_mode(resolved, mode)
    lock_path = lock_file_path(resolved, mode=resolved_mode)
    pid = get_daemon_pid(resolved, mode=resolved_mode)
    if pid or is_lock_held(lock_path):
        _terminate_pids(_find_mode_daemon_pids(resolved, resolved_mode), keep_pid=pid)
        logger.info("BRIEF daemon (%s) already running (PID %s).", resolved_mode, pid)
        return True

    _terminate_pids(_find_mode_daemon_pids(resolved, resolved_mode))
    resolved.state_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_file_path(resolved, mode=resolved_mode)

    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "run",
        "--state-dir",
        str(resolved.state_dir),
        "--memory-dir",
        str(resolved.memory_dir),
    ]
    if resolved.config_path is not None:
        cmd.extend(["--config", str(resolved.config_path)])
    if resolved_mode != "all":
        cmd.extend(["--mode", resolved_mode])

    with log_path.open("a", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            cwd=str(_REPO_ROOT),
        )

    for _ in range(20):
        if proc.poll() is not None:
            logger.error("BRIEF daemon exited prematurely with code %s.", proc.returncode)
            return False
        if get_daemon_pid(resolved, mode=resolved_mode) is not None:
            return True
        time.sleep(0.1)

    return proc.poll() is None


def stop_daemon(
    cfg: BriefConfig | None = None,
    *,
    mode: str | None = None,
    state_dir: Path | str | None = None,
) -> bool:
    """Stop the running BRIEF daemon gracefully (SIGTERM with SIGKILL fallback)."""
    resolved = _resolve_cfg(cfg, state_dir=state_dir)
    resolved_mode = _resolve_mode(resolved, mode)
    pid_path = pid_file_path(resolved, mode=resolved_mode)
    pid = get_daemon_pid(resolved, mode=resolved_mode)
    if not pid:
        _terminate_pids(_find_mode_daemon_pids(resolved, resolved_mode))
        pid_path.unlink(missing_ok=True)
        return True

    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(25):
            if not _is_daemon_pid_alive(pid):
                break
            time.sleep(0.1)
        if _is_daemon_pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
            time.sleep(0.2)
    except OSError as exc:
        logger.warning("Error while stopping BRIEF daemon PID %s: %s", pid, exc)

    _terminate_pids(_find_mode_daemon_pids(resolved, resolved_mode), keep_pid=None)
    pid_path.unlink(missing_ok=True)
    return True


def ensure_brief_daemon_running(
    cfg: BriefConfig | None = None,
    *,
    mode: str | None = None,
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    memory_dir: Path | str | None = None,
) -> bool:
    """Idempotently ensure the singleton BRIEF daemon is running."""
    resolved = _resolve_cfg(
        cfg,
        config_path=config_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
    )
    resolved_mode = _resolve_mode(resolved, mode)
    if get_daemon_pid(resolved, mode=resolved_mode) is not None:
        return True
    return start_daemon_background(resolved, mode=resolved_mode)


def _normalize_brief_reload_mode(mode: str | None) -> str:
    """Normalize a single BRIEF reload mode to 'gate', 'reader', or 'all'."""
    normalized = str(mode or "").strip().lower()
    if normalized not in _VALID_BRIEF_RELOAD_MODES:
        raise ValueError(
            f"Invalid BRIEF reload mode {mode!r}; expected one of {_VALID_BRIEF_RELOAD_MODES}"
        )
    return normalized


def _normalize_brief_reload_modes(
    modes: str | Sequence[str] | set[str],
) -> list[str]:
    """Normalize target BRIEF reload modes, expanding 'all' to ('gate', 'reader', 'all')."""
    if isinstance(modes, str):
        raw_items = [tok.strip().lower() for tok in modes.split(",") if tok.strip()]
    else:
        raw_items = [str(tok).strip().lower() for tok in (modes or ()) if str(tok).strip()]

    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        expanded = _VALID_BRIEF_RELOAD_MODES if item == "all" else (item,)
        for mode in expanded:
            if mode in _VALID_BRIEF_RELOAD_MODES and mode not in seen:
                seen.add(mode)
                result.append(mode)
    return result


def _brief_reload_requests_path(state_dir: Path | str = DEFAULT_STATE_DIR) -> Path:
    return Path(state_dir) / BRIEF_RELOAD_REQUESTS_FILENAME


def _brief_applied_ledger_path(mode: str, state_dir: Path | str = DEFAULT_STATE_DIR) -> Path:
    norm_mode = _normalize_brief_reload_mode(mode)
    return Path(state_dir) / f"brief_reload_applied_{norm_mode}.json"


def _read_json_dict_safe(path: Path) -> dict[str, Any] | None:
    """Safely read a JSON dictionary without raising on missing or corrupt files."""
    try:
        if not path.exists():
            return None
        raw = path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError, TypeError):
        return None


def _locked_update_json_dict(
    path: Path,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Atomically read-modify-write a JSON dictionary using flock and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current = _read_json_dict_safe(path)
            if current is None:
                current = {}
            updated = updater(dict(current))
            tmp_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, path)
            return updated
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def queue_brief_reload_request(
    modes: str | Sequence[str] | set[str] = ("gate", "reader"),
    *,
    reason: str = "BRIEF reload requested",
    build_id: str | None = None,
    initiator: str = "forge",
    state_dir: Path | str = DEFAULT_STATE_DIR,
) -> dict[str, Any]:
    """Atomically record a monotonic reload request per BRIEF mode in brief_reload_requests.json."""
    target_modes = _normalize_brief_reload_modes(modes)
    if not target_modes:
        return {
            "queued": False,
            "request_id": None,
            "requested_at": 0.0,
            "modes": [],
            "ledger_path": None,
        }

    now_ts = time.time()
    request_id = f"{int(now_ts * 1000)}-{uuid.uuid4().hex[:8]}"
    ledger_path = _brief_reload_requests_path(state_dir)

    def _updater(data: dict[str, Any]) -> dict[str, Any]:
        modes_map = data.get("modes")
        if not isinstance(modes_map, dict):
            modes_map = {}
        for target_mode in target_modes:
            modes_map[target_mode] = {
                "request_id": request_id,
                "requested_at": now_ts,
                "reason": str(reason or "BRIEF reload requested"),
                "build_id": build_id,
                "initiator": str(initiator or "forge"),
            }
        data["version"] = 1
        data["updated_at"] = now_ts
        data["modes"] = modes_map
        return data

    updated = _locked_update_json_dict(ledger_path, _updater)
    return {
        "queued": bool(updated),
        "request_id": request_id,
        "requested_at": now_ts,
        "modes": target_modes,
        "ledger_path": str(ledger_path),
    }


def mark_brief_reload_applied(
    mode: str,
    request_id: str,
    *,
    auto: bool = True,
    state_dir: Path | str = DEFAULT_STATE_DIR,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Persist an applied reload request_id into the per-mode BRIEF applied ledger."""
    norm_mode = _normalize_brief_reload_mode(mode)
    applied_path = _brief_applied_ledger_path(norm_mode, state_dir=state_dir)
    req_id_str = str(request_id or "").strip()
    effective_now = time.time() if now_ts is None else float(now_ts)

    def _updater(data: dict[str, Any]) -> dict[str, Any]:
        raw_entries = data.get("entries")
        entries = (
            [e for e in raw_entries if isinstance(e, dict) and e.get("request_id")]
            if isinstance(raw_entries, list)
            else []
        )
        if req_id_str and not any(str(e.get("request_id")) == req_id_str for e in entries):
            entries.append(
                {
                    "request_id": req_id_str,
                    "applied_at": effective_now,
                    "auto": bool(auto),
                }
            )
        entries = entries[-_BRIEF_AUTO_RELOAD_APPLIED_MAX:]
        data["version"] = 1
        data["mode"] = norm_mode
        data["updated_at"] = effective_now
        data["entries"] = entries
        return data

    return _locked_update_json_dict(applied_path, _updater)


def get_pending_brief_reload_request(
    mode: str,
    *,
    boot_time: float | None = None,
    state_dir: Path | str = DEFAULT_STATE_DIR,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Return the newest unapplied BRIEF reload request for `mode`, respecting TTL and circuit breaker."""
    norm_mode = _normalize_brief_reload_mode(mode)
    effective_boot_time = _PROCESS_BOOT_TIME if boot_time is None else float(boot_time)
    effective_now = time.time() if now_ts is None else float(now_ts)

    applied_data = _read_json_dict_safe(_brief_applied_ledger_path(norm_mode, state_dir=state_dir)) or {}
    raw_entries = applied_data.get("entries")
    entries = [e for e in raw_entries if isinstance(e, dict)] if isinstance(raw_entries, list) else []

    applied_ids: set[str] = set()
    recent_auto_count = 0
    for entry in entries:
        req_id = str(entry.get("request_id") or "").strip()
        if req_id:
            applied_ids.add(req_id)
        if bool(entry.get("auto")):
            try:
                applied_at = float(entry.get("applied_at", 0.0))
            except (TypeError, ValueError):
                applied_at = 0.0
            if applied_at > 0 and (effective_now - applied_at) <= _BRIEF_AUTO_RELOAD_CB_WINDOW_SECONDS:
                recent_auto_count += 1

    if recent_auto_count >= _BRIEF_AUTO_RELOAD_CB_LIMIT:
        logger.warning(
            "BRIEF auto-reload circuit breaker active for %s: %d auto-reloads in the last %ds; suppressing pending reload.",
            norm_mode,
            recent_auto_count,
            int(_BRIEF_AUTO_RELOAD_CB_WINDOW_SECONDS),
        )
        return None

    ledger = _read_json_dict_safe(_brief_reload_requests_path(state_dir))
    if not ledger:
        return None

    modes_map = ledger.get("modes")
    lookup_modes: tuple[str, ...] = ("all", "gate", "reader") if norm_mode == "all" else (norm_mode, "all")
    min_requested_at = effective_boot_time - _BRIEF_AUTO_RELOAD_MAX_AGE_SECONDS
    candidates: list[dict[str, Any]] = []

    for target_mode in lookup_modes:
        entry = None
        if isinstance(modes_map, dict) and isinstance(modes_map.get(target_mode), dict):
            entry = modes_map.get(target_mode)
        elif isinstance(ledger.get(target_mode), dict):
            entry = ledger.get(target_mode)
        if not isinstance(entry, dict):
            continue

        req_id = str(entry.get("request_id") or "").strip()
        if not req_id or req_id in applied_ids:
            continue
        try:
            requested_at = float(entry.get("requested_at", 0.0))
        except (TypeError, ValueError):
            continue
        if requested_at <= 0.0 or requested_at < min_requested_at:
            continue

        cand = dict(entry)
        cand["request_id"] = req_id
        cand["requested_at"] = requested_at
        candidates.append(cand)

    if not candidates:
        return None

    candidates.sort(key=lambda item: (float(item["requested_at"]), str(item["request_id"])))
    return candidates[-1]


def build_brief_reload_argv(cfg: BriefConfig, mode: str) -> list[str]:
    """Build deterministic argv for in-place os.execv reload of the BRIEF daemon."""
    resolved_mode = _resolve_mode(cfg, mode)
    argv = [
        sys.executable,
        str(Path(__file__).resolve()),
        "run",
        "--state-dir",
        str(cfg.state_dir),
        "--memory-dir",
        str(cfg.memory_dir),
    ]
    if cfg.config_path is not None:
        argv.extend(["--config", str(cfg.config_path)])
    if resolved_mode != "all":
        argv.extend(["--mode", resolved_mode])
    if cfg.dry_run:
        argv.append("--dry-run")
    return argv


def run_daemon_loop(
    cfg: BriefConfig | None = None,
    max_ticks: int | None = None,
    *,
    mode: str | None = None,
    runner: BriefDaemonRunner | None = None,
    stop_event: threading.Event | None = None,
    acquire_lock: bool = True,
    tick_sleep_seconds: float | None = None,
    enable_auto_reload: bool = True,
    boot_time: float | None = None,
    execv_fn: Callable[[str, list[str]], Any] | None = None,
) -> bool:
    """Acquire singleton lock and run the BRIEF daemon loop until signaled or `max_ticks`."""
    resolved = _resolve_cfg(cfg)
    resolved_mode = _resolve_mode(resolved, mode)
    loop_boot_time = time.time() if boot_time is None else float(boot_time)
    lock_handle = None
    pid_path = pid_file_path(resolved, mode=resolved_mode)
    lock_path = lock_file_path(resolved, mode=resolved_mode)

    if acquire_lock:
        lock_handle = acquire_singleton_lock(lock_path)
        if lock_handle is None:
            logger.info("BRIEF daemon (%s) already running (lock held). Exiting.", resolved_mode)
            return False
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    local_stop = stop_event or threading.Event()
    prev_sigterm = None
    prev_sigint = None
    installed_signals = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("BRIEF daemon received signal %s; stopping cleanly.", signum)
        local_stop.set()

    if threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        prev_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        installed_signals = True

    if runner is not None:
        active_runner = runner
    elif resolved_mode == resolved.runtime_mode:
        active_runner = BriefDaemonRunner(resolved)
    else:
        active_runner = BriefDaemonRunner(resolved, mode=resolved_mode)

    sleep_step = (
        max(0.05, float(tick_sleep_seconds))
        if tick_sleep_seconds is not None
        else max(0.5, min(5.0, float(resolved.router_interval_seconds)))
    )

    ticks = 0
    try:
        while not local_stop.is_set():
            if max_ticks is not None and ticks >= max_ticks:
                break
            ticks += 1

            try:
                active_runner.run_tick()
            except Exception:
                logger.exception("Unhandled exception in BRIEF daemon tick")

            if max_ticks is not None and ticks >= max_ticks:
                break

            if enable_auto_reload and max_ticks is None and not local_stop.is_set():
                pending = get_pending_brief_reload_request(
                    resolved_mode,
                    boot_time=loop_boot_time,
                    state_dir=resolved.state_dir,
                )
                if pending is not None:
                    req_id = str(pending["request_id"])
                    logger.info(
                        "BRIEF daemon (%s) applying pending auto-reload request %s (%s).",
                        resolved_mode,
                        req_id,
                        pending.get("reason") or "reload requested",
                    )
                    mark_brief_reload_applied(
                        resolved_mode,
                        req_id,
                        auto=True,
                        state_dir=resolved.state_dir,
                    )
                    if acquire_lock and lock_handle is not None:
                        try:
                            pid_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        release_singleton_lock(lock_handle)
                        lock_handle = None
                    with contextlib.suppress(OSError):
                        sys.stdout.flush()
                    with contextlib.suppress(OSError):
                        sys.stderr.flush()
                    reload_argv = build_brief_reload_argv(resolved, resolved_mode)
                    (execv_fn or os.execv)(sys.executable, reload_argv)
                    break

            local_stop.wait(timeout=sleep_step)
    finally:
        if installed_signals:
            with contextlib.suppress(Exception):
                signal.signal(signal.SIGTERM, prev_sigterm)
                signal.signal(signal.SIGINT, prev_sigint)
        if acquire_lock and lock_handle is not None:
            try:
                pid_path.unlink(missing_ok=True)
            except OSError:
                pass
            release_singleton_lock(lock_handle)
            lock_handle = None

    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BRIEF singleton background daemon.")
    parser.add_argument(
        "action",
        nargs="?",
        choices=("run", "start", "stop", "restart", "status", "json"),
        default="status",
        help="Daemon action (default: status).",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional BriefConfig TOML path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override state directory.")
    parser.add_argument("--memory-dir", type=Path, default=None, help="Override memory directory.")
    parser.add_argument(
        "--mode",
        choices=("all", "reader", "gate"),
        default=None,
        help="Runtime privilege mode (defaults to BriefConfig.runtime_mode).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run mode.")
    parser.add_argument("--max-ticks", type=int, default=None, help="Optional max ticks for run.")
    args = parser.parse_args(argv)

    cfg = _resolve_cfg(
        config_path=args.config,
        state_dir=args.state_dir,
        memory_dir=args.memory_dir,
    )
    if args.dry_run:
        cfg.dry_run = True
    if args.mode is not None:
        cfg.runtime_mode = _resolve_mode(cfg, args.mode)
    mode = cfg.runtime_mode

    if args.action == "run":
        ok = run_daemon_loop(cfg, max_ticks=args.max_ticks, mode=mode)
        return 0 if ok else 1
    if args.action == "start":
        return 0 if start_daemon_background(cfg, mode=mode) else 1
    if args.action == "stop":
        return 0 if stop_daemon(cfg, mode=mode) else 1
    if args.action == "restart":
        stop_daemon(cfg, mode=mode)
        time.sleep(0.5)
        return 0 if start_daemon_background(cfg, mode=mode) else 1
    if args.action == "json":
        print(json.dumps(get_daemon_status(cfg, mode=mode), indent=2, sort_keys=True))
        return 0

    st = get_daemon_status(cfg, mode=mode)
    status_label = "RUNNING" if st["running"] else "STOPPED"
    print(f"BRIEF Daemon: {status_label}")
    print(f"  Mode        : {st['mode']}")
    if st["pid"] is not None:
        print(f"  PID         : {st['pid']}")
    print(f"  State Dir   : {st['state_dir']}")
    print(f"  Log File    : {st['log_file']}")
    print(f"  Kill Switch : {'ACTIVE' if st['kill_switch_active'] else 'inactive'}")
    print(f"  Quiet Hours : {'active' if st['quiet_hours'] else 'inactive'}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
