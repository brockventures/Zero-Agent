"""Idempotent, zero-LLM timer event producers for BRIEF."""

from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import fcntl
import inspect
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.brief.config import DEFAULT_MARKETING_PROTECTED_SENDERS, BriefConfig
from tools.brief.queue import BriefQueue
from tools.brief.tasks import (
    _parse_month_day,
    merge_personal_tasks_into_scan,
    scan_dated_reminders,
    scan_personal_tasks,
    scan_tasks_for_daily_review,
    scan_upcoming_birthdays,
    scan_upcoming_renewals,
)
from tools.brief.watchers import (
    CALENDAR_API_BASE,
    DEFAULT_GOOGLE_OAUTH_PATH,
    GMAIL_API_BASE,
    GoogleReadonlyApiClient,
    _extract_email_set,
    _extract_gmail_body_text,
    _extract_html_text,
    _extract_http_status,
    _format_calendar_when,
    _format_pt_timestamp,
    _format_utc_iso,
    _is_self_declined,
    _normalize_email,
    _normalize_headers_map,
    _parse_calendar_iso_datetime,
    _parse_gmail_received_at,
    classify_gmail_filter,
)

logger = logging.getLogger(__name__)


def _resolve_pt_datetime(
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


def _build_task_scan(
    *,
    now_ts: float,
    tz_name: str,
    task_dir: Path | str | None = None,
    personal_tasks_path: Path | str | None = None,
    config: BriefConfig | None = None,
) -> dict[str, Any]:
    resolved_task_dir = (
        Path(task_dir)
        if task_dir is not None
        else (config.task_dir if config is not None else None)
    )
    resolved_personal_path = (
        Path(personal_tasks_path)
        if personal_tasks_path is not None
        else (config.personal_tasks_path if config is not None else None)
    )
    if resolved_task_dir is not None:
        open_stale_days = config.task_open_stale_days if config is not None else 3
        blocked_stale_days = config.task_blocked_stale_days if config is not None else 6
        backoff_days = (
            config.task_staleness_backoff_days if config is not None else (3, 7, 14)
        )
        return scan_tasks_for_daily_review(
            resolved_task_dir,
            now=now_ts,
            open_stale_days=open_stale_days,
            blocked_stale_days=blocked_stale_days,
            backoff_days=backoff_days,
            tz_name=tz_name,
            personal_tasks_path=resolved_personal_path,
        )

    base_scan: dict[str, Any] = {
        "open_count": 0,
        "blocked_count": 0,
        "due_tasks": [],
        "stale_tasks": [],
        "actionable_tasks": [],
        "has_actionable_items": False,
    }
    if resolved_personal_path is not None and resolved_personal_path.is_file():
        personal_scan = scan_personal_tasks(
            resolved_personal_path,
            now=now_ts,
            tz_name=tz_name,
        )
        return merge_personal_tasks_into_scan(base_scan, personal_scan)
    return base_scan


def _clean_capped_text(raw: Any, *, max_chars: int = 240) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = " ".join(_extract_html_text(text).split()).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


def _format_description_snippet(raw: Any, *, max_chars: int = 240) -> str:
    return _clean_capped_text(raw, max_chars=max_chars)


def _resolve_event_sort_key(
    ev: Mapping[str, Any],
    tz_name: str,
) -> tuple[float, int, str]:
    start_obj = ev.get("start")
    is_all_day = False
    sort_ts = float("inf")
    if isinstance(start_obj, Mapping):
        dt_str = str(start_obj.get("dateTime") or "").strip()
        date_str = str(start_obj.get("date") or "").strip()
        if dt_str:
            parsed = _parse_calendar_iso_datetime(dt_str, tz_name)
            if parsed is not None:
                sort_ts = parsed.timestamp()
        elif date_str:
            is_all_day = True
            try:
                d = date.fromisoformat(date_str)
                sort_ts = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz_name)).timestamp()
            except ValueError:
                pass
    summary = str(ev.get("summary") or "(untitled event)").strip().lower()
    return (sort_ts, 0 if is_all_day else 1, summary)


def delivery_rollup_path(state_dir: Path | str) -> Path:
    """Return the path to the atomic Morning Brief delivery rollup file."""
    return Path(state_dir) / "delivery_rollup.json"


@contextlib.contextmanager
def _state_file_lock(state_dir: Path, lock_name: str) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / lock_name
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _rollup_lock(state_dir: Path) -> Iterator[None]:
    with _state_file_lock(state_dir, ".delivery_rollup.lock"):
        yield


def _atomic_write_rollup_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _normalize_rollup_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _normalize_rollup_url(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw.rstrip("/")
    clean_path = parsed.path.rstrip("/") if parsed.path not in ("", "/") else parsed.path
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), clean_path, parsed.query, "")
    )


def _read_rollup_items_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if isinstance(data, Mapping):
        raw_items = data.get("items")
    elif isinstance(data, list):
        raw_items = data
    else:
        return []
    if not isinstance(raw_items, list):
        return []
    return [dict(entry) for entry in raw_items if isinstance(entry, Mapping)]


def _peek_delivery_rollup(state_dir: Path | str) -> list[dict[str, Any]]:
    resolved_dir = Path(state_dir)
    path = delivery_rollup_path(resolved_dir)
    if not path.is_file():
        return []
    with _rollup_lock(resolved_dir):
        return _read_rollup_items_unlocked(path)


def record_rolled_delivery(
    state_dir: Path | str,
    *,
    item: str,
    status: str,
    eta: str = "",
    carrier: str = "",
    url: str = "",
    source_session: str = "",
    now: float | datetime | None = None,
    tz_name: str = "America/Los_Angeles",
) -> dict[str, Any]:
    """Record or update a routine order/shipment update for the next Morning Brief."""
    item_clean = _normalize_rollup_text(item)
    if not item_clean:
        raise ValueError("item must be a non-empty string.")
    status_clean = _normalize_rollup_text(status).lower()
    if not status_clean:
        raise ValueError("status must be a non-empty string.")

    eta_clean = _normalize_rollup_text(eta)
    carrier_clean = _normalize_rollup_text(carrier)
    url_clean = str(url or "").strip()
    session_clean = str(source_session or "").strip()

    effective_tz = tz_name or "America/Los_Angeles"
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    ts = dt.timestamp()
    ts_pt = _format_pt_timestamp(ts, tz_name=effective_tz)

    norm_item = item_clean.lower()
    norm_status = status_clean
    norm_url = _normalize_rollup_url(url_clean)

    resolved_dir = Path(state_dir)
    path = delivery_rollup_path(resolved_dir)

    with _rollup_lock(resolved_dir):
        items = _read_rollup_items_unlocked(path)
        matched_idx: int | None = None
        for idx, existing in enumerate(items):
            existing_url = _normalize_rollup_url(existing.get("url"))
            if norm_url and existing_url and existing_url == norm_url:
                matched_idx = idx
                break
            existing_item = _normalize_rollup_text(existing.get("item")).lower()
            existing_status = _normalize_rollup_text(existing.get("status")).lower()
            if existing_item == norm_item and existing_status == norm_status:
                matched_idx = idx
                break

        if matched_idx is not None:
            existing = items[matched_idx]
            entry: dict[str, Any] = {
                "item": item_clean,
                "status": status_clean,
                "eta": eta_clean or _normalize_rollup_text(existing.get("eta")),
                "carrier": carrier_clean or _normalize_rollup_text(existing.get("carrier")),
                "url": url_clean or str(existing.get("url") or "").strip(),
                "source_session": session_clean
                or str(existing.get("source_session") or "").strip(),
                "recorded_at": existing.get("recorded_at", ts),
                "recorded_at_pt": existing.get("recorded_at_pt", ts_pt),
                "updated_at": ts,
                "updated_at_pt": ts_pt,
            }
            items[matched_idx] = entry
        else:
            entry = {
                "item": item_clean,
                "status": status_clean,
                "eta": eta_clean,
                "carrier": carrier_clean,
                "url": url_clean,
                "source_session": session_clean,
                "recorded_at": ts,
                "recorded_at_pt": ts_pt,
                "updated_at": ts,
                "updated_at_pt": ts_pt,
            }
            items.append(entry)

        _atomic_write_rollup_json(
            path,
            {
                "items": items,
                "updated_at": ts,
                "updated_at_pt": ts_pt,
            },
        )
        return dict(entry)


def drain_delivery_rollup(state_dir: Path | str) -> list[dict[str, Any]]:
    """Atomically read and clear rolled-up delivery items for Morning Brief consumption."""
    resolved_dir = Path(state_dir)
    path = delivery_rollup_path(resolved_dir)
    if not path.is_file():
        return []
    with _rollup_lock(resolved_dir):
        items = _read_rollup_items_unlocked(path)
        _atomic_write_rollup_json(path, {"items": []})
        return items


def _normalize_lookahead_event(
    ev: Mapping[str, Any],
    *,
    cal_id: str,
    is_context_calendar: bool,
    tz_name: str,
) -> dict[str, Any]:
    start_obj = ev.get("start")
    is_all_day = (
        isinstance(start_obj, Mapping)
        and not str(start_obj.get("dateTime") or "").strip()
        and bool(str(start_obj.get("date") or "").strip())
    )
    organizer_obj = ev.get("organizer") if isinstance(ev.get("organizer"), Mapping) else {}
    creator_obj = ev.get("creator") if isinstance(ev.get("creator"), Mapping) else {}
    organizer = str(
        organizer_obj.get("email")
        or organizer_obj.get("displayName")
        or creator_obj.get("email")
        or creator_obj.get("displayName")
        or ""
    ).strip()

    attendees: list[str] = []
    raw_attendees = ev.get("attendees")
    if isinstance(raw_attendees, list):
        for att in raw_attendees:
            if isinstance(att, Mapping):
                if att.get("self"):
                    continue
                label = str(att.get("displayName") or att.get("email") or "").strip()
            elif isinstance(att, str):
                label = att.strip()
            else:
                label = ""
            if label:
                attendees.append(label)
            if len(attendees) >= 8:
                break

    return {
        "calendar_id": cal_id,
        "is_context_calendar": is_context_calendar,
        "event_id": str(ev.get("id") or "").strip(),
        "summary": str(ev.get("summary") or "(untitled event)").strip(),
        "start": _format_calendar_when(ev.get("start"), tz_name),
        "end": _format_calendar_when(ev.get("end"), tz_name),
        "is_all_day": is_all_day,
        "location": str(ev.get("location") or "").strip(),
        "organizer": organizer,
        "attendees": attendees,
        "description_snippet": _format_description_snippet(ev.get("description")),
    }


def _resolve_readonly_api_client(
    explicit_client: Any | None,
    config: BriefConfig | None,
    *,
    label: str,
) -> Any | None:
    if explicit_client is not None:
        return explicit_client
    if config is None:
        return None
    readonly_path = Path(config.readonly_token_path)
    has_credentials = readonly_path.is_file() or (
        bool(config.allow_shared_readonly_fallback)
        and DEFAULT_GOOGLE_OAUTH_PATH.is_file()
    )
    if not has_credentials:
        return None
    try:
        return GoogleReadonlyApiClient(config=config)
    except Exception:
        logger.warning(
            "BRIEF %s failed to initialize read-only Google API client",
            label,
            exc_info=True,
        )
        return None


def _gmail_list_messages(
    client: Any,
    *,
    query: str,
    max_results: int,
) -> list[Mapping[str, Any]]:
    capped_max = max(1, int(max_results))
    url = f"{GMAIL_API_BASE}/users/me/messages"
    page_token: str | None = None
    seen_tokens: set[str] = set()
    stubs: list[Mapping[str, Any]] = []

    while len(stubs) < capped_max:
        remaining = capped_max - len(stubs)
        params: dict[str, Any] = {
            "q": query,
            "maxResults": remaining,
        }
        if page_token:
            params["pageToken"] = page_token

        if hasattr(client, "get"):
            page = client.get(url, params=params)
        elif hasattr(client, "list_messages"):
            page = client.list_messages(
                q=query,
                max_results=remaining,
                page_token=page_token,
            )
        else:
            raise TypeError("gmail_client must expose get() or list_messages()")

        if not isinstance(page, Mapping):
            break
        raw_msgs = page.get("messages") or ()
        for item in raw_msgs:
            if isinstance(item, Mapping):
                stubs.append(item)
                if len(stubs) >= capped_max:
                    break

        next_page = str(page.get("nextPageToken") or "").strip()
        if not next_page or next_page in seen_tokens or len(stubs) >= capped_max:
            break
        seen_tokens.add(next_page)
        page_token = next_page

    return stubs


def _gmail_get_message(
    client: Any,
    msg_id: str,
    *,
    msg_format: str = "metadata",
) -> Mapping[str, Any] | None:
    encoded_id = urllib.parse.quote(msg_id, safe="")
    url = f"{GMAIL_API_BASE}/users/me/messages/{encoded_id}"
    try:
        if hasattr(client, "get"):
            msg = client.get(url, params={"format": msg_format})
        elif hasattr(client, "get_message"):
            msg = client.get_message(msg_id)
        else:
            raise TypeError("gmail_client must expose get() or get_message()")
    except Exception as exc:
        if _extract_http_status(exc) == 404:
            return None
        raise
    return msg if isinstance(msg, Mapping) else None


def _parse_sender_display_and_email(raw_from: str) -> tuple[str, str]:
    parsed_name, parsed_addr = parseaddr(str(raw_from or "").strip())
    addr = _normalize_email(parsed_addr or raw_from)
    name = _clean_capped_text(
        parsed_name.strip().strip('"').strip("'"),
        max_chars=80,
    )
    return (name or addr or "(unknown)", addr)


_ACTIONABLE_TRIAGE_KEYWORDS = (
    "ready for store pickup",
    "ready for pickup",
    "action required",
    "library notice",
    "due back",
    "enrollment confirmation",
    "finish creating",
    "complete your account",
    "invitation",
    "rsvp",
    "appointment",
    "urgent",
    "early dismissal",
    "school",
)
_NEWSLETTER_TRIAGE_KEYWORDS = (
    "newsletter",
    "digest",
    "roundup",
    "chronicle",
    "weekly",
    "bulletin",
    "recnews",
    "edition",
)
_TRANSACTIONAL_TRIAGE_KEYWORDS = (
    "amazon",
    "order",
    "delivery",
    "shipping",
    "shipped",
    "delivered",
    "receipt",
    "invoice",
    "payment received",
    "tracking",
)
_PROMO_ALWAYS_DROP_LABELS = frozenset({"SENT", "DRAFT", "TRASH", "SPAM"})

_SWEEP_NEWSLETTER_KEYWORDS = (
    *_NEWSLETTER_TRIAGE_KEYWORDS,
    "substack",
    "beehiiv",
    "briefing",
    "dispatch",
    "gazette",
)
_SWEEP_NEWSLETTER_DOMAINS = (
    "substack.com",
    "beehiiv.com",
    "mailchi.mp",
    "convertkit.com",
    "buttondown.email",
    "ghost.io",
    "revue.email",
    "medium.com",
    "patreon.com",
)
_SWEEP_NON_NEWSLETTER_ACTIONABLE_KEYWORDS = (
    "ready for store pickup",
    "ready for pickup",
    "action required",
    "library notice",
    "due back",
    "enrollment confirmation",
    "finish creating",
    "complete your account",
    "invitation",
    "rsvp",
    "appointment",
    "urgent",
    "early dismissal",
)
_SWEEP_PROMO_DISCOUNT_KEYWORDS = (
    "% off",
    "flash sale",
    "coupon",
    "clearance",
    "discount",
)
_SWEEP_LOW_SIGNAL_PROMO_KEYWORDS = (
    *_SWEEP_PROMO_DISCOUNT_KEYWORDS,
    "sale",
    "promo",
    "promotion",
    "offer",
    "deal",
    "rewards",
    "unsubscribe",
    "marketing",
)
_SWEEP_AUTOMATED_SENDER_HINTS = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "notifications@",
    "notification@",
    "updates@",
    "automated@",
    "mailer@",
    "info@",
    "support@",
    "orders@",
    "shipment",
)
_NEWSLETTER_URL_RE = re.compile(r"https?://\S+")
_NEWSLETTER_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")
_NEWSLETTER_BULLET_PREFIX_RE = re.compile(r"^(?:[-*•▪·‣]+|\d+[.)])\s*")
_NEWSLETTER_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_HTML_BLOCK_BREAK_RE = re.compile(
    r"(?i)<(?:br\s*/?|/(?:p|div|li|tr|h[1-6]|section|article))>"
)


def _decode_b64url_utf8(raw_data: str) -> str:
    padded = raw_data + ("=" * ((4 - len(raw_data) % 4) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except (ValueError, UnicodeDecodeError):
        return ""


_DEFAULT_NEWSLETTER_BODY_MAX_CHARS = 10000
_DEFAULT_NEWSLETTER_BULLET_MAX_CHARS = 300
_DEFAULT_NEWSLETTER_MAX_BULLETS = 4
_LONG_NEWSLETTER_MAX_BULLETS = 8
_LONG_NEWSLETTER_BODY_THRESHOLD = 1500
_MAX_NEWSLETTER_DESCRIPTION_CHARS = 1800


def _extract_newsletter_body_text(
    payload: Mapping[str, Any] | None,
    *,
    snippet: str = "",
    max_chars: int = _DEFAULT_NEWSLETTER_BODY_MAX_CHARS,
) -> str:
    """Extract readable newsletter text while preserving paragraph/list line breaks."""
    plain_chunks: list[str] = []
    html_chunks: list[str] = []

    def _walk(part: Mapping[str, Any] | None) -> None:
        if not isinstance(part, Mapping):
            return
        mime = str(part.get("mimeType") or "").lower()
        body_data = str((part.get("body") or {}).get("data") or "")
        if body_data:
            decoded = _decode_b64url_utf8(body_data)
            if mime == "text/html":
                html_chunks.append(decoded)
            elif mime == "text/plain" or not mime.startswith("multipart/"):
                plain_chunks.append(decoded)
        for child in part.get("parts") or ():
            _walk(child)

    _walk(payload)
    if html_chunks and not any(c.strip() for c in plain_chunks):
        joined_html = "\n".join(html_chunks)
        with_breaks = _HTML_BLOCK_BREAK_RE.sub("\n", joined_html)
        lines = [_extract_html_text(line) for line in with_breaks.splitlines()]
        text = "\n".join(line for line in lines if line)
        if text:
            return text[:max_chars] if len(text) > max_chars else text
    return _extract_gmail_body_text(payload, snippet=snippet, max_chars=max_chars)
_NEWSLETTER_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"view\s+(?:this\s+email\s+)?in\s+(?:your\s+)?browser"
    r"|view\s+online"
    r"|read\s+in\s+(?:the\s+)?app"
    r"|open\s+in\s+(?:the\s+)?app"
    r"|unsubscribe"
    r"|manage\s+(?:your\s+)?(?:email\s+)?preferences"
    r"|update\s+(?:your\s+)?(?:email\s+)?preferences"
    r"|email\s+preferences"
    r"|privacy\s+policy"
    r"|terms\s+of\s+(?:service|use)"
    r"|all\s+rights\s+reserved"
    r"|copyright\s*©?"
    r"|©\s*\d{4}"
    r"|you(?:'re|\s+are)\s+receiving\s+this"
    r"|forwarded\s+this\s+email"
    r"|click\s+here"
    r"|advertisement"
    r"|sponsored\s+by"
    r"|sent\s+via\s+substack"
    r"|follow\s+us\s+on"
    r")",
    re.IGNORECASE,
)
_NEWSLETTER_GREETING_RE = re.compile(
    r"^(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening)|happy\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b[^.!?]{0,40}[,!]?$",
    re.IGNORECASE,
)


def classify_morning_sweep_candidate(
    candidate: Mapping[str, Any],
    *,
    headers: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Classify a morning sweep candidate into `('skip'|'newsletter'|'low_signal', reason)`."""
    if candidate.get("is_vip") or candidate.get("is_allowlisted"):
        return ("skip", "protected_sender")

    sender = str(candidate.get("sender") or "")
    sender_email = str(candidate.get("sender_email") or "").strip().lower()
    subject = str(candidate.get("subject") or "")
    snippet = str(candidate.get("snippet") or "")
    labels = {
        str(lbl).strip().upper()
        for lbl in (candidate.get("labels") or ())
        if str(lbl).strip()
    }
    s_low = f"{sender} {sender_email}".lower()
    sub_low = subject.lower()
    snip_low = snippet.lower()
    hdrs = headers or {}
    has_list_id = bool(str(hdrs.get("list-id") or "").strip())
    has_list_unsub = bool(str(hdrs.get("list-unsubscribe") or "").strip())

    if any(kw in sub_low or kw in snip_low for kw in _SWEEP_NON_NEWSLETTER_ACTIONABLE_KEYWORDS):
        return ("skip", "actionable")

    explicit_nl = any(
        kw in s_low or kw in sub_low or kw in snip_low for kw in _SWEEP_NEWSLETTER_KEYWORDS
    )
    domain_nl = any(
        sender_email.endswith((f"@{dom}", f".{dom}"))
        for dom in _SWEEP_NEWSLETTER_DOMAINS
    )
    promo_discount = any(
        kw in sub_low or kw in snip_low for kw in _SWEEP_PROMO_DISCOUNT_KEYWORDS
    )

    if (explicit_nl or domain_nl or has_list_id) and not (
        promo_discount
        and not domain_nl
        and "newsletter" not in sub_low
        and "digest" not in sub_low
        and "chronicle" not in sub_low
    ):
        return ("newsletter", "newsletter")

    if any(kw in s_low or kw in sub_low for kw in _TRANSACTIONAL_TRIAGE_KEYWORDS):
        return ("low_signal", "receipt")

    if (
        promo_discount
        or "CATEGORY_PROMOTIONS" in labels
        or any(kw in sub_low or kw in snip_low for kw in _SWEEP_LOW_SIGNAL_PROMO_KEYWORDS)
    ):
        return ("low_signal", "promo")

    if (
        labels & {"CATEGORY_SOCIAL", "CATEGORY_FORUMS", "CATEGORY_UPDATES"}
        or has_list_unsub
        or any(hint in sender_email for hint in _SWEEP_AUTOMATED_SENDER_HINTS)
    ):
        return ("low_signal", "notification")

    return ("skip", "human_or_unknown")


def _truncate_bullet_text(text: str, max_chars: int = _DEFAULT_NEWSLETTER_BULLET_MAX_CHARS) -> str:
    cleaned = " ".join(text.split()).strip(" -|•▪·")
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    sliced = cleaned[: max_chars - 3].rstrip()
    if " " in sliced and len(sliced) > 40:
        sliced = sliced.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return sliced + "..."


def resolve_newsletter_max_bullets(body_text: str) -> int:
    """Return 8 max bullets for longer multi-section newsletters (>=1500 chars), else 4."""
    return (
        _LONG_NEWSLETTER_MAX_BULLETS
        if len(str(body_text or "").strip()) >= _LONG_NEWSLETTER_BODY_THRESHOLD
        else _DEFAULT_NEWSLETTER_MAX_BULLETS
    )


def format_newsletter_card_description(
    bullets: Sequence[str],
    *,
    subject: str = "",
    max_chars: int = _MAX_NEWSLETTER_DESCRIPTION_CHARS,
) -> tuple[list[str], str]:
    """Join newsletter bullets into a description capped at `max_chars` without mid-bullet splits."""
    kept: list[str] = []
    current_len = 0
    for bullet in bullets:
        clean_bullet = str(bullet or "").strip()
        if not clean_bullet:
            continue
        line = f"- {clean_bullet}"
        added_len = len(line) if not kept else len(line) + 1
        if kept and current_len + added_len > max_chars:
            break
        if not kept and len(line) > max_chars:
            capped = _truncate_bullet_text(clean_bullet, max_chars=max(1, max_chars - 2))
            kept.append(capped)
            break
        kept.append(clean_bullet)
        current_len += added_len

    if kept:
        return kept, "\n".join(f"- {b}" for b in kept)

    fallback = _truncate_bullet_text(subject or "(no subject)", max_chars=max(1, max_chars - 2))
    return [], f"- {fallback}"


def extract_newsletter_summary_bullets(
    body_text: str,
    *,
    snippet: str = "",
    subject: str = "",
    max_bullets: int | None = None,
    max_bullet_chars: int = _DEFAULT_NEWSLETTER_BULLET_MAX_CHARS,
) -> list[str]:
    """Extract concise, complete-sentence bullet points from newsletter content."""
    raw = str(body_text or "").strip() or str(snippet or "").strip()
    effective_max_bullets = (
        resolve_newsletter_max_bullets(raw)
        if max_bullets is None
        else max(1, int(max_bullets))
    )
    if not raw:
        fallback = _truncate_bullet_text(
            str(subject or "Newsletter summary"),
            max_chars=max_bullet_chars,
        )
        return [fallback] if fallback else []

    if "<" in raw and ">" in raw:
        raw = _extract_html_text(raw)
    raw = _NEWSLETTER_MD_LINK_RE.sub(r"\1", raw)
    raw = _NEWSLETTER_URL_RE.sub("", raw)

    subject_norm = " ".join(str(subject or "").split()).strip().casefold()
    candidates: list[str] = []
    for raw_line in raw.splitlines():
        line = _NEWSLETTER_BULLET_PREFIX_RE.sub("", raw_line).strip()
        if not line:
            continue
        if "|" in line and len(line) > 100:
            segments = [seg.strip() for seg in line.split("|") if seg.strip()]
        else:
            segments = [line]
        for seg in segments:
            for sent in _NEWSLETTER_SENTENCE_SPLIT_RE.split(seg):
                part = _NEWSLETTER_BULLET_PREFIX_RE.sub("", sent).strip()
                if part:
                    candidates.append(part)

    bullets: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        cleaned = " ".join(cand.split()).strip(" -|•▪·")
        if len(cleaned) < 16:
            continue
        if _NEWSLETTER_BOILERPLATE_RE.search(cleaned):
            continue
        if _NEWSLETTER_GREETING_RE.match(cleaned):
            continue
        if subject_norm and cleaned.casefold() == subject_norm:
            continue
        capped = _truncate_bullet_text(cleaned, max_chars=max_bullet_chars)
        key = capped.casefold()
        if key in seen:
            continue
        seen.add(key)
        bullets.append(capped)
        if len(bullets) >= effective_max_bullets:
            break

    if len(bullets) == 1 and ("; " in raw or " — " in raw):
        split_parts = re.split(r";\s+|\s+—\s+", bullets[0])
        if len(split_parts) >= 2:
            refined = [
                _truncate_bullet_text(p, max_chars=max_bullet_chars)
                for p in split_parts
                if len(p.strip()) >= 14 and not _NEWSLETTER_BOILERPLATE_RE.search(p)
            ]
            if len(refined) >= 2:
                bullets = refined[:effective_max_bullets]

    if not bullets:
        fallback_src = str(snippet or "").strip() or raw or str(subject or "")
        fallback = _truncate_bullet_text(
            _NEWSLETTER_URL_RE.sub("", fallback_src),
            max_chars=max_bullet_chars,
        )
        if fallback:
            bullets.append(fallback)

    return bullets


def build_morning_inbox_sweep_cards(
    sweep_scan: Mapping[str, Any],
    *,
    newsletter_contents: Mapping[str, str] | None = None,
    candidate_headers: Mapping[str, Mapping[str, str]] | None = None,
    config: BriefConfig | None = None,
    max_newsletter_cards: int = 10,
) -> list[dict[str, Any]]:
    """Build per-newsletter cards and one grouped low-signal card for Morning Inbox Sweep."""
    del config
    candidates = [
        c for c in (sweep_scan.get("candidates") or ()) if isinstance(c, Mapping)
    ]
    nl_contents = newsletter_contents or sweep_scan.get("newsletter_contents") or {}
    if not isinstance(nl_contents, Mapping):
        nl_contents = {}
    hdrs_by_tid = candidate_headers or sweep_scan.get("candidate_headers") or {}
    if not isinstance(hdrs_by_tid, Mapping):
        hdrs_by_tid = {}

    newsletters: list[Mapping[str, Any]] = []
    low_signal: list[tuple[Mapping[str, Any], str]] = []
    for cand in candidates:
        tid = str(cand.get("thread_id") or "").strip()
        if not tid:
            continue
        cand_hdrs = hdrs_by_tid.get(tid) if isinstance(hdrs_by_tid.get(tid), Mapping) else None
        category, reason = classify_morning_sweep_candidate(cand, headers=cand_hdrs)
        if category == "newsletter":
            newsletters.append(cand)
        elif category == "low_signal":
            low_signal.append((cand, reason))

    cards: list[dict[str, Any]] = []
    for cand in newsletters[: max(1, int(max_newsletter_cards))]:
        tid = str(cand.get("thread_id") or "").strip()
        sender = _clean_capped_text(cand.get("sender") or "(unknown)", max_chars=80) or "(unknown)"
        subject = _clean_capped_text(cand.get("subject") or "(no subject)", max_chars=120) or "(no subject)"
        raw_body = str(nl_contents.get(tid) or cand.get("body_text") or "").strip()
        snippet = str(cand.get("snippet") or "").strip()
        bullets = extract_newsletter_summary_bullets(
            raw_body,
            snippet=snippet,
            subject=subject,
            max_bullets=resolve_newsletter_max_bullets(raw_body),
            max_bullet_chars=_DEFAULT_NEWSLETTER_BULLET_MAX_CHARS,
        )
        if not bullets and snippet:
            bullets = [_truncate_bullet_text(snippet, max_chars=_DEFAULT_NEWSLETTER_BULLET_MAX_CHARS)]
        title = (
            subject
            if sender.casefold() in subject.casefold()
            else f"{sender} — {subject}"
        )
        bullets, description = format_newsletter_card_description(
            bullets,
            subject=subject,
            max_chars=_MAX_NEWSLETTER_DESCRIPTION_CHARS,
        )
        cards.append(
            {
                "kind": "newsletter",
                "title": _clean_capped_text(title, max_chars=200),
                "description": description,
                "bullets": bullets,
                "thread_id": tid,
                "sender": sender,
                "subject": subject,
                "action_label": "Archive",
            }
        )

    if low_signal:
        thread_items: list[dict[str, str]] = []
        lines: list[str] = []
        for cand, reason in low_signal:
            tid = str(cand.get("thread_id") or "").strip()
            sender = _clean_capped_text(cand.get("sender") or "(unknown)", max_chars=60) or "(unknown)"
            subject = _clean_capped_text(cand.get("subject") or "(no subject)", max_chars=100) or "(no subject)"
            thread_items.append(
                {
                    "thread_id": tid,
                    "sender": sender,
                    "subject": subject,
                    "reason": reason,
                }
            )
            reason_suffix = f" ({reason})" if reason else ""
            lines.append(f"- **{sender}** — {subject}{reason_suffix}")

        count = len(thread_items)
        noun = "Thread" if count == 1 else "Threads"
        group_card: dict[str, Any] = {
            "kind": "low_signal_group",
            "title": f"Morning Inbox Sweep — {count} Low-Signal {noun}",
            "description": "\n".join(lines),
            "thread_ids": [item["thread_id"] for item in thread_items],
            "threads": thread_items,
            "action_label": "Archive" if count == 1 else f"Archive all {count}",
        }
        if count == 1:
            group_card["thread_id"] = thread_items[0]["thread_id"]
        cards.append(group_card)

    return cards


def fetch_unread_inbox_triage(
    *,
    now_ts: float,
    tz_name: str = "America/Los_Angeles",
    unread_days: int = 7,
    max_messages: int = 25,
    config: BriefConfig | None = None,
    gmail_client: Any | None = None,
) -> dict[str, Any] | None:
    """Fetch and sanitize priority unread inbox items using BRIEF's read-only Gmail client."""
    client = _resolve_readonly_api_client(gmail_client, config, label="inbox_triage")
    if client is None:
        return None

    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    effective_days = max(1, int(unread_days))
    effective_max = max(1, int(max_messages))
    query = f"in:inbox is:unread newer_than:{effective_days}d"

    try:
        stubs = _gmail_list_messages(client, query=query, max_results=effective_max)
    except Exception:
        logger.warning("BRIEF unread inbox triage list failed", exc_info=True)
        return None

    allowlisted = list(config.allowlisted_emails) if config is not None else []
    vip_senders = list(config.vip_senders) if config is not None else []
    auto_allow = list(config.automated_domain_allowlist) if config is not None else []
    blocked_domains = list(config.blocked_domains) if config is not None else []
    vip_set = _extract_email_set(vip_senders)

    scanned_count = 0
    priority_items: list[dict[str, Any]] = []
    newsletters: list[str] = []
    seen_newsletters: set[str] = set()
    transactional_count = 0

    for stub in stubs[:effective_max]:
        msg_id = str(stub.get("id") or "").strip()
        if not msg_id:
            continue
        if isinstance(stub.get("payload"), Mapping):
            msg: Mapping[str, Any] | None = stub
        else:
            try:
                msg = _gmail_get_message(client, msg_id)
            except Exception:
                logger.warning("BRIEF unread inbox triage failed for message %s", msg_id, exc_info=True)
                continue
        if msg is None:
            continue

        scanned_count += 1
        labels = msg.get("labelIds") or []
        payload = msg.get("payload") if isinstance(msg.get("payload"), Mapping) else {}
        raw_headers = payload.get("headers") or []
        header_map = _normalize_headers_map(raw_headers)
        sender_raw = header_map.get("from", "").strip()

        mode, _reason = classify_gmail_filter(
            labels,
            raw_headers,
            sender_raw,
            allowlisted,
            allowlisted_emails=allowlisted,
            vip_senders=vip_senders,
            automated_domain_allowlist=auto_allow,
            blocked_domains=blocked_domains,
        )
        if mode == "drop":
            continue

        sender_display, sender_addr = _parse_sender_display_and_email(sender_raw)
        is_vip = bool(sender_addr and sender_addr in vip_set)
        subject = _clean_capped_text(
            header_map.get("subject", "(no subject)") or "(no subject)",
            max_chars=160,
        ) or "(no subject)"
        snippet = _clean_capped_text(msg.get("snippet") or "", max_chars=240)
        received_ts = _parse_gmail_received_at(msg, header_map, now_ts)
        received_pt = _format_pt_timestamp(received_ts, tz_name=effective_tz)

        s_low = sender_raw.lower()
        sub_low = subject.lower()
        snip_low = snippet.lower()
        is_actionable = is_vip or any(
            kw in sub_low or kw in snip_low for kw in _ACTIONABLE_TRIAGE_KEYWORDS
        )

        if not is_actionable and any(
            kw in s_low or kw in sub_low for kw in _NEWSLETTER_TRIAGE_KEYWORDS
        ):
            nl_key = sender_display.lower()
            if nl_key and nl_key not in seen_newsletters and len(newsletters) < 15:
                seen_newsletters.add(nl_key)
                newsletters.append(sender_display)
            continue

        if not is_actionable and any(
            kw in s_low or kw in sub_low for kw in _TRANSACTIONAL_TRIAGE_KEYWORDS
        ):
            transactional_count += 1
            continue

        priority_items.append(
            {
                "id": str(msg.get("id") or msg_id).strip(),
                "thread_id": str(msg.get("threadId") or msg_id).strip(),
                "from": sender_display,
                "from_email": sender_addr,
                "subject": subject,
                "snippet": snippet,
                "received_pt": received_pt,
                "vip": is_vip,
            }
        )

    priority_items.sort(key=lambda item: (0 if item["vip"] else 1))
    capped_priority = priority_items[:15]

    return {
        "query": query,
        "lookback_days": effective_days,
        "scanned_count": scanned_count,
        "priority_count": len(capped_priority),
        "newsletter_count": len(newsletters),
        "transactional_count": transactional_count,
        "priority_items": capped_priority,
        "newsletters": newsletters,
    }


def fetch_inbox_archive_candidates(
    now_ts: float | None = None,
    tz_name: str = "America/Los_Angeles",
    lookback_days: int = 7,
    max_messages: int = 30,
    config: BriefConfig | None = None,
    gmail_client: Any | None = None,
) -> dict[str, Any] | None:
    """Fetch recent non-starred inbox threads for morning archive sweep triage."""
    client = _resolve_readonly_api_client(gmail_client, config, label="morning_inbox_sweep")
    if client is None:
        return None

    effective_now = time.time() if now_ts is None else float(now_ts)
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    effective_days = max(1, int(lookback_days))
    effective_max = max(1, int(max_messages))
    query = f"in:inbox -is:starred newer_than:{effective_days}d"

    try:
        stubs = _gmail_list_messages(client, query=query, max_results=effective_max)
    except Exception:
        logger.warning("BRIEF morning inbox sweep list failed", exc_info=True)
        return None

    allowlist_set = _extract_email_set(config.allowlisted_emails if config is not None else ())
    vip_set = _extract_email_set(config.vip_senders if config is not None else ())

    scanned_count = 0
    candidates: list[dict[str, Any]] = []
    by_thread_id: dict[str, dict[str, Any]] = {}

    for stub in stubs[:effective_max]:
        msg_id = str(stub.get("id") or "").strip()
        if not msg_id:
            continue
        if isinstance(stub.get("payload"), Mapping):
            msg: Mapping[str, Any] | None = stub
        else:
            try:
                msg = _gmail_get_message(client, msg_id)
            except Exception:
                logger.warning(
                    "BRIEF morning inbox sweep failed for message %s",
                    msg_id,
                    exc_info=True,
                )
                continue
        if msg is None:
            continue

        scanned_count += 1
        raw_labels = msg.get("labelIds") or []
        labels = [str(lbl).strip() for lbl in raw_labels if str(lbl).strip()]
        label_set = {lbl.upper() for lbl in labels}
        if any(lbl in label_set for lbl in _PROMO_ALWAYS_DROP_LABELS):
            continue

        actual_id = str(msg.get("id") or msg_id).strip()
        thread_id = str(msg.get("threadId") or actual_id).strip()
        is_unread = "UNREAD" in label_set

        existing = by_thread_id.get(thread_id)
        if existing is not None:
            if is_unread:
                existing["is_unread"] = True
            continue

        payload = msg.get("payload") if isinstance(msg.get("payload"), Mapping) else {}
        raw_headers = payload.get("headers") or []
        header_map = _normalize_headers_map(raw_headers)
        sender_raw = header_map.get("from", "").strip()
        sender_display, sender_addr = _parse_sender_display_and_email(sender_raw)
        subject = _clean_capped_text(
            header_map.get("subject", "(no subject)") or "(no subject)",
            max_chars=160,
        ) or "(no subject)"
        snippet = _clean_capped_text(msg.get("snippet") or "", max_chars=240)
        received_ts = _parse_gmail_received_at(msg, header_map, effective_now)
        date_pt = _format_pt_timestamp(received_ts, tz_name=effective_tz)

        item: dict[str, Any] = {
            "thread_id": thread_id,
            "message_id": actual_id,
            "sender": sender_display,
            "sender_email": sender_addr,
            "subject": subject,
            "date_pt": date_pt,
            "is_unread": is_unread,
            "labels": labels,
            "snippet": snippet,
            "is_vip": bool(sender_addr and sender_addr in vip_set),
            "is_allowlisted": bool(sender_addr and sender_addr in allowlist_set),
        }
        by_thread_id[thread_id] = item
        candidates.append(item)

    return {
        "query": query,
        "lookback_days": effective_days,
        "scanned_count": scanned_count,
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def enqueue_morning_inbox_sweep(
    queue: BriefQueue,
    now: float | datetime | None = None,
    tz_name: str = "America/Los_Angeles",
    config: BriefConfig | None = None,
    gmail_client: Any | None = None,
    lookback_days: int = 7,
    max_messages: int = 30,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue today's morning inbox archive sweep event idempotently (zero LLM calls)."""
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    sweep_scan = fetch_inbox_archive_candidates(
        now_ts=ts,
        tz_name=effective_tz,
        lookback_days=lookback_days,
        max_messages=max_messages,
        config=config,
        gmail_client=gmail_client,
    )
    if sweep_scan is None:
        return None

    candidates = list(sweep_scan.get("candidates") or [])
    if skip_if_empty and not candidates:
        return None

    client = _resolve_readonly_api_client(gmail_client, config, label="morning_inbox_sweep")
    newsletter_contents: dict[str, str] = {}
    candidate_headers: dict[str, dict[str, str]] = {}
    for cand in candidates:
        tid = str(cand.get("thread_id") or "").strip()
        msg_id = str(cand.get("message_id") or tid).strip()
        if not tid or not msg_id:
            continue
        category, _ = classify_morning_sweep_candidate(cand)
        if category == "newsletter" and client is not None:
            try:
                full_msg = _gmail_get_message(client, msg_id, msg_format="full")
            except Exception:
                logger.warning(
                    "BRIEF morning inbox sweep full fetch failed for message %s",
                    msg_id,
                    exc_info=True,
                )
                full_msg = None
            if isinstance(full_msg, Mapping):
                full_payload = (
                    full_msg.get("payload")
                    if isinstance(full_msg.get("payload"), Mapping)
                    else {}
                )
                full_hdrs = _normalize_headers_map(full_payload.get("headers") or [])
                if full_hdrs:
                    candidate_headers[tid] = {
                        k: v
                        for k, v in full_hdrs.items()
                        if k in {"list-id", "list-unsubscribe", "precedence"} and v
                    }
                extracted = _extract_newsletter_body_text(
                    full_payload,
                    snippet=str(full_msg.get("snippet") or cand.get("snippet") or ""),
                    max_chars=_DEFAULT_NEWSLETTER_BODY_MAX_CHARS,
                )
                if extracted:
                    newsletter_contents[tid] = extracted

    sweep_cards = build_morning_inbox_sweep_cards(
        sweep_scan,
        newsletter_contents=newsletter_contents,
        candidate_headers=candidate_headers,
        config=config,
    )

    payload_dict: dict[str, Any] = {
        "type": "morning_inbox_sweep",
        "date": date_str,
        "triggered_at_pt": _format_pt_timestamp(ts, tz_name=effective_tz),
        "query": sweep_scan["query"],
        "lookback_days": sweep_scan["lookback_days"],
        "scanned_count": sweep_scan["scanned_count"],
        "candidate_count": len(candidates),
        "candidates": candidates,
        "newsletter_contents": newsletter_contents,
        "sweep_cards": sweep_cards,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="morning-inbox-sweep",
        target_tag="timer/morning-inbox-sweep",
        external_id=f"morning-inbox-sweep-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


def _fetch_calendar_window_items(
    *,
    start_ts: float,
    end_ts: float,
    tz_name: str,
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
    label: str = "lookahead",
) -> tuple[list[str], list[tuple[str, bool, Mapping[str, Any]]]] | None:
    """Fetch raw non-cancelled, non-declined calendar events over `[start_ts, end_ts]`."""
    client = _resolve_readonly_api_client(calendar_client, config, label=label)
    if client is None:
        return None

    if config is not None:
        primary_ids = [str(cid).strip() for cid in config.calendar_ids if str(cid).strip()]
        context_ids = [str(cid).strip() for cid in config.context_calendar_ids if str(cid).strip()]
    else:
        primary_ids = []
        context_ids = []

    context_set = set(context_ids)
    calendar_ids = list(dict.fromkeys([*primary_ids, *context_ids])) or ["primary"]

    time_min = _format_utc_iso(datetime.fromtimestamp(float(start_ts), tz=UTC))
    time_max = _format_utc_iso(datetime.fromtimestamp(float(end_ts), tz=UTC))

    calendars_scanned: list[str] = []
    collected: list[tuple[str, bool, Mapping[str, Any]]] = []

    for cal_id in calendar_ids:
        encoded_cal = urllib.parse.quote(cal_id, safe="")
        url = f"{CALENDAR_API_BASE}/calendars/{encoded_cal}/events"
        page_token: str | None = None
        seen_tokens: set[str] = set()
        cal_items: list[Mapping[str, Any]] = []

        try:
            while True:
                params: dict[str, Any] = {
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "timeMin": time_min,
                    "timeMax": time_max,
                }
                if page_token:
                    params["pageToken"] = page_token

                if hasattr(client, "get"):
                    page = client.get(url, params=params)
                elif hasattr(client, "list_events"):
                    page = client.list_events(
                        calendar_id=cal_id,
                        page_token=page_token,
                        time_min=time_min,
                        time_max=time_max,
                        single_events=True,
                    )
                else:
                    raise TypeError("calendar_client must expose get() or list_events()")

                if isinstance(page, Mapping):
                    for item in page.get("items") or ():
                        if isinstance(item, Mapping):
                            cal_items.append(item)
                    next_page = str(page.get("nextPageToken") or "").strip()
                else:
                    next_page = ""

                if not next_page or next_page in seen_tokens:
                    break
                seen_tokens.add(next_page)
                page_token = next_page
        except Exception:
            logger.warning("BRIEF calendar %s failed for calendar %s", label, cal_id, exc_info=True)
            continue

        calendars_scanned.append(cal_id)
        is_ctx = cal_id in context_set
        for ev in cal_items:
            if str(ev.get("status") or "").strip().lower() == "cancelled":
                continue
            if _is_self_declined(ev):
                continue
            collected.append((cal_id, is_ctx, ev))

    if not calendars_scanned:
        return None
    return (calendars_scanned, collected)


def fetch_calendar_lookahead(
    *,
    now_ts: float,
    tz_name: str,
    horizon_hours: int,
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
) -> dict[str, Any] | None:
    """Fetch and normalize upcoming calendar events across configured calendars.

    Degrades gracefully (returns None without hitting the network) when
    `calendar_client` is None and read-only OAuth credentials are unavailable.
    """
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    effective_horizon = max(0, int(horizon_hours))

    start_ts = float(now_ts)
    end_ts = start_ts + (float(effective_horizon) * 3600.0)
    window_res = _fetch_calendar_window_items(
        start_ts=start_ts,
        end_ts=end_ts,
        tz_name=effective_tz,
        config=config,
        calendar_client=calendar_client,
        label="lookahead",
    )
    if window_res is None:
        return None

    calendars_scanned, raw_items = window_res
    collected: list[tuple[tuple[float, int, str], dict[str, Any]]] = []
    for cal_id, is_ctx, ev in raw_items:
        normalized = _normalize_lookahead_event(
            ev,
            cal_id=cal_id,
            is_context_calendar=is_ctx,
            tz_name=effective_tz,
        )
        sort_key = _resolve_event_sort_key(ev, effective_tz)
        collected.append((sort_key, normalized))

    collected.sort(key=lambda pair: (*pair[0], pair[1]["calendar_id"], pair[1]["event_id"]))
    events = [pair[1] for pair in collected]

    return {
        "window_start_pt": _format_pt_timestamp(start_ts, tz_name=effective_tz),
        "window_end_pt": _format_pt_timestamp(end_ts, tz_name=effective_tz),
        "horizon_hours": effective_horizon,
        "calendars_scanned": calendars_scanned,
        "event_count": len(events),
        "events": events,
    }


def enqueue_morning_brief(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    task_dir: Path | str | None = None,
    personal_tasks_path: Path | str | None = None,
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
    lookahead_hours: int = 36,
) -> int | None:
    """Enqueue today's morning brief timer event idempotently (zero LLM calls)."""
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()
    payload_dict: dict[str, Any] = {
        "type": "morning_brief",
        "date": date_str,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
    }
    if task_dir is not None or personal_tasks_path is not None or config is not None:
        payload_dict["task_scan"] = _build_task_scan(
            now_ts=ts,
            tz_name=effective_tz,
            task_dir=task_dir,
            personal_tasks_path=personal_tasks_path,
            config=config,
        )
    calendar_lookahead = fetch_calendar_lookahead(
        now_ts=ts,
        tz_name=effective_tz,
        horizon_hours=lookahead_hours,
        config=config,
        calendar_client=calendar_client,
    )
    if calendar_lookahead is not None:
        payload_dict["calendar_lookahead"] = calendar_lookahead
    rolled_items: list[dict[str, Any]] = []
    if config is not None:
        rolled_items = _peek_delivery_rollup(config.state_dir)
        if rolled_items:
            payload_dict["pending_deliveries"] = rolled_items
    payload = json.dumps(payload_dict, sort_keys=True)
    ev_id = queue.enqueue_event(
        source="timer",
        key="morning-brief",
        target_tag="timer/morning-brief",
        external_id=f"morning-brief-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )
    if ev_id is not None and config is not None and rolled_items:
        drain_delivery_rollup(config.state_dir)
    return ev_id


def enqueue_evening_radar(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
    gmail_client: Any | None = None,
    lookahead_hours: int = 30,
    include_inbox: bool | None = None,
    skip_if_no_events: bool = True,
) -> int | None:
    """Enqueue today's evening calendar + unread inbox triage radar idempotently (zero LLM calls)."""
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    calendar_lookahead = fetch_calendar_lookahead(
        now_ts=ts,
        tz_name=effective_tz,
        horizon_hours=lookahead_hours,
        config=config,
        calendar_client=calendar_client,
    )

    should_include_inbox = (
        bool(config.evening_radar_include_inbox if config is not None else True)
        if include_inbox is None
        else bool(include_inbox)
    )
    inbox_triage: dict[str, Any] | None = None
    if should_include_inbox:
        unread_days = config.evening_radar_unread_days if config is not None else 7
        max_unread = config.evening_radar_max_unread if config is not None else 25
        inbox_triage = fetch_unread_inbox_triage(
            now_ts=ts,
            tz_name=effective_tz,
            unread_days=unread_days,
            max_messages=max_unread,
            config=config,
            gmail_client=gmail_client,
        )

    cal_is_empty = (
        calendar_lookahead is not None
        and int(calendar_lookahead.get("event_count") or 0) == 0
    )
    inbox_is_empty = (
        inbox_triage is not None
        and int(inbox_triage.get("priority_count") or 0) == 0
    )
    has_priority_inbox = (
        inbox_triage is not None
        and int(inbox_triage.get("priority_count") or 0) > 0
    )
    if skip_if_no_events:
        if cal_is_empty and not has_priority_inbox:
            return None
        if calendar_lookahead is None and inbox_is_empty:
            return None

    payload_dict: dict[str, Any] = {
        "type": "evening_radar",
        "date": date_str,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
    }
    if calendar_lookahead is not None:
        payload_dict["calendar_lookahead"] = calendar_lookahead
    if inbox_triage is not None:
        payload_dict["inbox_triage"] = inbox_triage

    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="evening-radar",
        target_tag="timer/evening-radar",
        external_id=f"evening-radar-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


def marketing_sweep_state_path(state_dir: Path | str) -> Path:
    """Return the path to the atomic marketing sweep state file inside `state_dir`."""
    return Path(state_dir) / "marketing_sweep_state.json"


def _normalize_marketing_state_unlocked(raw_data: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "last_run_date": "",
        "last_period_id": "",
        "unsubscribed_emails": [],
        "protected_senders": [],
        "last_senders": [],
    }
    if not isinstance(raw_data, Mapping):
        return base

    last_run_date = str(raw_data.get("last_run_date") or "").strip()
    last_period_id = str(raw_data.get("last_period_id") or "").strip()

    unsub_seen: set[str] = set()
    unsub_emails: list[str] = []
    for item in raw_data.get("unsubscribed_emails") or ():
        norm = _normalize_email(str(item))
        if norm and norm not in unsub_seen:
            unsub_seen.add(norm)
            unsub_emails.append(norm)

    prot_seen: set[str] = set()
    prot_senders: list[str] = []
    for item in raw_data.get("protected_senders") or ():
        cleaned = " ".join(str(item or "").split()).strip().lower()
        if cleaned and cleaned not in prot_seen:
            prot_seen.add(cleaned)
            prot_senders.append(cleaned)

    last_senders = [
        dict(entry)
        for entry in (raw_data.get("last_senders") or ())
        if isinstance(entry, Mapping)
    ]

    return {
        "last_run_date": last_run_date,
        "last_period_id": last_period_id,
        "unsubscribed_emails": unsub_emails,
        "protected_senders": prot_senders,
        "last_senders": last_senders,
    }


def _read_marketing_state_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return _normalize_marketing_state_unlocked(None)
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return _normalize_marketing_state_unlocked(None)
        return _normalize_marketing_state_unlocked(json.loads(raw))
    except (OSError, json.JSONDecodeError, ValueError):
        return _normalize_marketing_state_unlocked(None)


def load_marketing_sweep_state(state_dir: Path | str) -> dict[str, Any]:
    """Load marketing sweep state atomically from `state_dir/marketing_sweep_state.json`."""
    resolved_dir = Path(state_dir)
    path = marketing_sweep_state_path(resolved_dir)
    if not path.is_file():
        return _normalize_marketing_state_unlocked(None)
    with _state_file_lock(resolved_dir, ".marketing_sweep_state.lock"):
        return _read_marketing_state_unlocked(path)


def record_marketing_unsubscribed(
    state_dir: Path | str,
    emails: Iterable[str],
    *,
    now: float | datetime | None = None,
    tz_name: str = "America/Los_Angeles",
) -> dict[str, Any]:
    """Atomically record unsubscribed promotional sender emails inside `state_dir`."""
    resolved_dir = Path(state_dir)
    path = marketing_sweep_state_path(resolved_dir)
    dt = _resolve_pt_datetime(now, tz_name=tz_name or "America/Los_Angeles")
    ts = dt.timestamp()
    ts_pt = _format_pt_timestamp(ts, tz_name=tz_name or "America/Los_Angeles")

    with _state_file_lock(resolved_dir, ".marketing_sweep_state.lock"):
        state = _read_marketing_state_unlocked(path)
        existing = set(state["unsubscribed_emails"])
        updated_list = list(state["unsubscribed_emails"])
        for raw in emails:
            norm = _normalize_email(str(raw))
            if norm and norm not in existing:
                existing.add(norm)
                updated_list.append(norm)
        state["unsubscribed_emails"] = updated_list
        state["updated_at"] = ts
        state["updated_at_pt"] = ts_pt
        _atomic_write_rollup_json(path, state)
        return dict(state)


def record_marketing_protected_senders(
    state_dir: Path | str,
    patterns: Iterable[str],
) -> dict[str, Any]:
    """Atomically record protected sender substring patterns inside `state_dir`."""
    resolved_dir = Path(state_dir)
    path = marketing_sweep_state_path(resolved_dir)

    with _state_file_lock(resolved_dir, ".marketing_sweep_state.lock"):
        state = _read_marketing_state_unlocked(path)
        existing = set(state["protected_senders"])
        updated_list = list(state["protected_senders"])
        for raw in patterns:
            cleaned = " ".join(str(raw or "").split()).strip().lower()
            if cleaned and cleaned not in existing:
                existing.add(cleaned)
                updated_list.append(cleaned)
        state["protected_senders"] = updated_list
        _atomic_write_rollup_json(path, state)
        return dict(state)


def resolve_biweekly_period_id(
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
) -> str:
    """Return a deterministic biweekly ISO bucket identifier (e.g., `2026-B24`)."""
    dt = _resolve_pt_datetime(now, tz_name=tz_name)
    iso_year, iso_week, _ = dt.isocalendar()
    bucket = (iso_week - 1) // 2 + 1
    return f"{iso_year}-B{bucket:02d}"


def is_marketing_sweep_due(
    state_dir: Path | str,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    interval_days: int = 14,
) -> bool:
    """Return True if enough days have elapsed since the previous marketing sweep."""
    state = load_marketing_sweep_state(state_dir)
    last_raw = str(state.get("last_run_date") or "").strip()
    if not last_raw:
        return True
    try:
        last_date = date.fromisoformat(last_raw)
    except ValueError:
        return True
    dt = _resolve_pt_datetime(now, tz_name=tz_name)
    eff_interval = max(1, int(interval_days))
    min_days = max(1, eff_interval - 2) if eff_interval >= 4 else eff_interval
    return (dt.date() - last_date).days >= min_days


def fetch_marketing_promotions(
    *,
    now_ts: float,
    tz_name: str = "America/Los_Angeles",
    lookback_days: int = 15,
    max_messages: int = 50,
    max_senders: int = 25,
    protected_senders: Iterable[str] | None = None,
    unsubscribed_emails: Iterable[str] | None = None,
    config: BriefConfig | None = None,
    gmail_client: Any | None = None,
) -> dict[str, Any] | None:
    """Scan Gmail `CATEGORY_PROMOTIONS` via read-only client and group sanitized senders."""
    client = _resolve_readonly_api_client(gmail_client, config, label="marketing_sweep")
    if client is None:
        return None

    del tz_name, now_ts
    effective_lookback = max(1, int(lookback_days))
    effective_max_msgs = max(1, int(max_messages))
    effective_max_senders = max(1, int(max_senders))
    query = f"category:promotions newer_than:{effective_lookback}d"

    try:
        stubs = _gmail_list_messages(client, query=query, max_results=effective_max_msgs)
    except Exception:
        logger.warning("BRIEF marketing sweep list failed", exc_info=True)
        return None

    own_set = _extract_email_set(config.allowlisted_emails if config is not None else ())
    unsub_set = _extract_email_set(unsubscribed_emails)

    prot_patterns: list[str] = []
    seen_prot: set[str] = set()
    config_prot = (
        config.marketing_protected_senders
        if config is not None
        else DEFAULT_MARKETING_PROTECTED_SENDERS
    )
    for src in (config_prot, protected_senders or ()):
        for pat in src:
            cleaned = " ".join(str(pat or "").split()).strip().lower()
            if cleaned and cleaned not in seen_prot:
                seen_prot.add(cleaned)
                prot_patterns.append(cleaned)

    counts: dict[str, dict[str, Any]] = {}
    scanned_count = 0
    matched_promo_count = 0
    skipped_protected = 0
    skipped_unsubscribed = 0

    for stub in stubs[:effective_max_msgs]:
        msg_id = str(stub.get("id") or "").strip()
        if not msg_id:
            continue
        if isinstance(stub.get("payload"), Mapping):
            msg: Mapping[str, Any] | None = stub
        else:
            try:
                msg = _gmail_get_message(client, msg_id)
            except Exception:
                logger.warning("BRIEF marketing sweep failed for message %s", msg_id, exc_info=True)
                continue
        if msg is None:
            continue

        scanned_count += 1
        has_labels = "labelIds" in msg
        labels = msg.get("labelIds") or []
        label_set = {str(lbl).strip().upper() for lbl in labels if str(lbl).strip()}
        if any(lbl in label_set for lbl in _PROMO_ALWAYS_DROP_LABELS):
            continue
        if has_labels and "CATEGORY_PROMOTIONS" not in label_set:
            continue

        payload = msg.get("payload") if isinstance(msg.get("payload"), Mapping) else {}
        raw_headers = payload.get("headers") or []
        header_map = _normalize_headers_map(raw_headers)
        sender_raw = header_map.get("from", "").strip()
        if not sender_raw:
            continue

        sender_display, sender_addr = _parse_sender_display_and_email(sender_raw)
        if not sender_addr or sender_addr in own_set:
            continue

        s_low = f"{sender_raw} {sender_display} {sender_addr}".lower()
        if any(pat in s_low for pat in prot_patterns):
            skipped_protected += 1
            continue
        if sender_addr in unsub_set:
            skipped_unsubscribed += 1
            continue

        matched_promo_count += 1
        subject = _clean_capped_text(header_map.get("subject") or "", max_chars=120)
        snippet = _clean_capped_text(msg.get("snippet") or "", max_chars=160)
        has_list_unsub = bool(header_map.get("list-unsubscribe", "").strip())

        entry = counts.get(sender_addr)
        if entry is None:
            entry = {
                "name": sender_display,
                "email": sender_addr,
                "count": 0,
                "has_list_unsubscribe": has_list_unsub,
                "sample_subjects": [],
                "sample_snippets": [],
            }
            counts[sender_addr] = entry
        entry["count"] += 1
        entry["has_list_unsubscribe"] = bool(entry["has_list_unsubscribe"] or has_list_unsub)
        if subject and subject not in entry["sample_subjects"] and len(entry["sample_subjects"]) < 3:
            entry["sample_subjects"].append(subject)
        if snippet and snippet not in entry["sample_snippets"] and len(entry["sample_snippets"]) < 2:
            entry["sample_snippets"].append(snippet)

    senders = sorted(
        counts.values(),
        key=lambda s: (-int(s["count"]), str(s["name"]).lower(), str(s["email"])),
    )[:effective_max_senders]

    return {
        "query": query,
        "lookback_days": effective_lookback,
        "scanned_count": scanned_count,
        "matched_promo_count": matched_promo_count,
        "skipped_protected": skipped_protected,
        "skipped_unsubscribed": skipped_unsubscribed,
        "sender_count": len(senders),
        "total_emails": sum(int(s["count"]) for s in senders),
        "senders": senders,
    }


def enqueue_marketing_sweep(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    config: BriefConfig | None = None,
    gmail_client: Any | None = None,
    state_dir: Path | str | None = None,
    lookback_days: int | None = None,
    interval_days: int | None = None,
    protected_senders: Iterable[str] | None = None,
    force: bool = False,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue the biweekly promotional email sweep timer event idempotently (zero LLM calls)."""
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    resolved_state_dir: Path | None = (
        Path(state_dir)
        if state_dir is not None
        else (config.state_dir if config is not None else None)
    )
    effective_interval = max(
        1,
        int(
            interval_days
            if interval_days is not None
            else (config.marketing_sweep_interval_days if config is not None else 14)
        ),
    )
    effective_lookback = max(
        1,
        int(
            lookback_days
            if lookback_days is not None
            else (config.marketing_sweep_lookback_days if config is not None else 15)
        ),
    )

    if (
        not force
        and resolved_state_dir is not None
        and not is_marketing_sweep_due(
            resolved_state_dir,
            now=dt,
            tz_name=effective_tz,
            interval_days=effective_interval,
        )
    ):
        return None

    state = (
        load_marketing_sweep_state(resolved_state_dir)
        if resolved_state_dir is not None
        else _normalize_marketing_state_unlocked(None)
    )
    merged_protected: list[str] = list(state.get("protected_senders") or [])
    if protected_senders is not None:
        merged_protected.extend(protected_senders)

    promo_scan = fetch_marketing_promotions(
        now_ts=ts,
        tz_name=effective_tz,
        lookback_days=effective_lookback,
        protected_senders=merged_protected,
        unsubscribed_emails=state.get("unsubscribed_emails") or (),
        config=config,
        gmail_client=gmail_client,
    )
    if promo_scan is None:
        return None

    period_id = resolve_biweekly_period_id(dt, tz_name=effective_tz)
    senders = list(promo_scan.get("senders") or [])

    if skip_if_empty and not senders:
        if resolved_state_dir is not None:
            path = marketing_sweep_state_path(resolved_state_dir)
            with _state_file_lock(resolved_state_dir, ".marketing_sweep_state.lock"):
                current = _read_marketing_state_unlocked(path)
                current["last_run_date"] = date_str
                current["last_period_id"] = period_id
                current["last_senders"] = []
                _atomic_write_rollup_json(path, current)
        return None

    payload_dict: dict[str, Any] = {
        "type": "marketing_sweep",
        "date": date_str,
        "period_id": period_id,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "lookback_days": effective_lookback,
        "scanned_count": promo_scan["scanned_count"],
        "skipped_protected": promo_scan["skipped_protected"],
        "skipped_unsubscribed": promo_scan["skipped_unsubscribed"],
        "sender_count": len(senders),
        "total_emails": promo_scan["total_emails"],
        "senders": senders,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    ev_id = queue.enqueue_event(
        source="timer",
        key="marketing-sweep",
        target_tag="timer/marketing-sweep",
        external_id=f"marketing-sweep-{period_id}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )

    if ev_id is not None and resolved_state_dir is not None:
        path = marketing_sweep_state_path(resolved_state_dir)
        with _state_file_lock(resolved_state_dir, ".marketing_sweep_state.lock"):
            current = _read_marketing_state_unlocked(path)
            current["last_run_date"] = date_str
            current["last_period_id"] = period_id
            current["last_senders"] = senders
            _atomic_write_rollup_json(path, current)

    return ev_id


def enqueue_daily_review(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    task_dir: Path | str | None = None,
    personal_tasks_path: Path | str | None = None,
    gate_store: Any | None = None,
    config: BriefConfig | None = None,
    skip_if_empty: bool = False,
) -> int | None:
    """Enqueue today's internal daily task review event idempotently (zero LLM calls)."""
    effective_tz = tz_name or (config.timezone if config is not None else "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    payload_dict: dict[str, Any] = {
        "type": "daily_review",
        "date": date_str,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
    }

    has_scan_context = (
        task_dir is not None
        or personal_tasks_path is not None
        or gate_store is not None
        or config is not None
        or skip_if_empty
    )
    three_strike_candidates: list[dict[str, Any]] = []
    resolved_gate_store = gate_store

    if has_scan_context:
        task_scan = _build_task_scan(
            now_ts=ts,
            tz_name=effective_tz,
            task_dir=task_dir,
            personal_tasks_path=personal_tasks_path,
            config=config,
        )

        if (
            resolved_gate_store is None
            and config is not None
            and config.gate_db_path.is_file()
        ):
            from tools.brief.gate import BriefGateStore

            resolved_gate_store = BriefGateStore(config.gate_db_path)
            resolved_gate_store.init_db()

        if resolved_gate_store is not None and hasattr(
            resolved_gate_store, "list_three_strike_candidates"
        ):
            threshold = config.dismissal_mute_strikes if config is not None else 3
            window_days = config.dismissal_window_days if config is not None else 30
            muted_domains = config.blocked_domains if config is not None else ()
            three_strike_candidates = resolved_gate_store.list_three_strike_candidates(
                threshold=threshold,
                window_days=window_days,
                now=ts,
                muted_domains=muted_domains,
            )

        has_actionable_items = bool(
            task_scan.get("has_actionable_items") or three_strike_candidates
        )
        if skip_if_empty and not has_actionable_items:
            return None

        payload_dict["task_scan"] = task_scan
        payload_dict["three_strike_mute_candidates"] = three_strike_candidates
        payload_dict["has_actionable_items"] = has_actionable_items

    payload = json.dumps(payload_dict, sort_keys=True)
    ev_id = queue.enqueue_event(
        source="internal",
        key="review",
        target_tag="internal/review",
        external_id=f"daily-review-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )
    if (
        ev_id is not None
        and three_strike_candidates
        and resolved_gate_store is not None
        and hasattr(resolved_gate_store, "mark_strikes_surfaced")
    ):
        resolved_gate_store.mark_strikes_surfaced(three_strike_candidates, now=ts)
    return ev_id


def dated_reminders_state_path(state_dir: Path | str) -> Path:
    """Return the path to the atomic dated reminders state file inside `state_dir`."""
    return Path(state_dir) / "dated_reminders_state.json"


def _normalize_dated_reminders_state(raw_data: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "last_run_date": "",
        "fired_ids": [],
    }
    if not isinstance(raw_data, Mapping):
        return base
    last_run_date = str(raw_data.get("last_run_date") or "").strip()
    seen: set[str] = set()
    fired_ids: list[str] = []
    for item in raw_data.get("fired_ids") or ():
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            fired_ids.append(cleaned)
    return {
        "last_run_date": last_run_date,
        "fired_ids": fired_ids,
    }


def _read_dated_reminders_state_unlocked(
    state_path: Path,
    reminders_path: Path | None = None,
) -> dict[str, Any]:
    if state_path.is_file():
        try:
            raw = state_path.read_text(encoding="utf-8").strip()
            if raw:
                return _normalize_dated_reminders_state(json.loads(raw))
        except (OSError, json.JSONDecodeError, ValueError):
            return _normalize_dated_reminders_state(None)

    if reminders_path is not None:
        legacy_fired_path = reminders_path.with_name("dated_reminders_fired.json")
        if legacy_fired_path.is_file():
            try:
                legacy_raw = json.loads(legacy_fired_path.read_text(encoding="utf-8"))
                if isinstance(legacy_raw, list):
                    return _normalize_dated_reminders_state({"fired_ids": legacy_raw})
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return _normalize_dated_reminders_state(None)


def load_dated_reminders_state(
    state_dir: Path | str,
    *,
    reminders_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load fired dated-reminder IDs atomically from `state_dir/dated_reminders_state.json`."""
    resolved_dir = Path(state_dir)
    path = dated_reminders_state_path(resolved_dir)
    rem_path = Path(reminders_path) if reminders_path is not None else None
    if not path.is_file() and (rem_path is None or not rem_path.with_name("dated_reminders_fired.json").is_file()):
        return _normalize_dated_reminders_state(None)
    with _state_file_lock(resolved_dir, ".dated_reminders_state.lock"):
        return _read_dated_reminders_state_unlocked(path, rem_path)


def enqueue_dated_reminders(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    reminders_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    config: BriefConfig | None = None,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue due dated reminders from `reminders.json` idempotently (zero LLM calls)."""
    effective_tz = tz_name or (getattr(config, "timezone", None) or "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    raw_reminders_path = (
        reminders_path
        if reminders_path is not None
        else (getattr(config, "reminders_path", None) if config is not None else None)
    )
    if raw_reminders_path is None:
        return None
    resolved_reminders_path = Path(raw_reminders_path)
    if not resolved_reminders_path.is_file():
        return None

    raw_state_dir = (
        state_dir
        if state_dir is not None
        else (getattr(config, "state_dir", None) if config is not None else None)
    )
    resolved_state_dir = Path(raw_state_dir) if raw_state_dir is not None else None

    fired_ids: list[str] = []
    if resolved_state_dir is not None:
        state = load_dated_reminders_state(
            resolved_state_dir,
            reminders_path=resolved_reminders_path,
        )
        fired_ids = list(state.get("fired_ids") or ())
    else:
        legacy_fired_path = resolved_reminders_path.with_name("dated_reminders_fired.json")
        if legacy_fired_path.is_file():
            try:
                legacy_raw = json.loads(legacy_fired_path.read_text(encoding="utf-8"))
                if isinstance(legacy_raw, list):
                    fired_ids = [str(item).strip() for item in legacy_raw if str(item).strip()]
            except (OSError, json.JSONDecodeError, ValueError):
                pass

    due_reminders = scan_dated_reminders(
        resolved_reminders_path,
        now=ts,
        tz_name=effective_tz,
        fired_ids=fired_ids,
    )
    if skip_if_empty and not due_reminders:
        return None

    payload_dict: dict[str, Any] = {
        "type": "dated_reminders",
        "date": date_str,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "count": len(due_reminders),
        "reminders": due_reminders,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    ev_id = queue.enqueue_event(
        source="timer",
        key="dated-reminders",
        target_tag="timer/dated-reminders",
        external_id=f"dated-reminders-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )
    if ev_id is not None and due_reminders and resolved_state_dir is not None:
        path = dated_reminders_state_path(resolved_state_dir)
        with _state_file_lock(resolved_state_dir, ".dated_reminders_state.lock"):
            current = _read_dated_reminders_state_unlocked(path, resolved_reminders_path)
            existing = set(current["fired_ids"])
            updated = list(current["fired_ids"])
            for rem in due_reminders:
                rem_id = str(rem.get("id") or "").strip()
                if rem_id and rem_id not in existing:
                    existing.add(rem_id)
                    updated.append(rem_id)
            current["fired_ids"] = updated
            current["last_run_date"] = date_str
            current["updated_at"] = ts
            current["updated_at_pt"] = _format_pt_timestamp(ts, tz_name=effective_tz)
            _atomic_write_rollup_json(path, current)
    return ev_id


_ANNIVERSARY_KEYWORDS = ("anniversary", "gotcha day", "wedding")


def _extract_calendar_anniversaries(
    calendar_lookahead: Mapping[str, Any] | None,
    *,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    if not isinstance(calendar_lookahead, Mapping):
        return []
    events = calendar_lookahead.get("events") or ()
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        summary = " ".join(str(ev.get("summary") or "").split()).strip()
        if not summary:
            continue
        low = summary.lower()
        if not any(kw in low for kw in _ANNIVERSARY_KEYWORDS):
            continue
        raw_start = str(ev.get("start") or "").strip()
        if len(raw_start) < 10:
            continue
        try:
            ev_date = date.fromisoformat(raw_start[:10])
        except ValueError:
            continue
        if not (start_date <= ev_date <= end_date):
            continue
        date_iso = ev_date.isoformat()
        dedup_key = (date_iso, low)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        items.append(
            {
                "date": date_iso,
                "kind": "anniversary",
                "name": summary,
                "label": summary,
                "source": "calendar",
            }
        )
    return items


def enqueue_weekly_proactive_digest(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
    reminders_path: Path | str | None = None,
    birthdays_csv_path: Path | str | None = None,
    friends_csv_path: Path | str | None = None,
    lookahead_days: int | None = None,
    renewal_days: int | None = None,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue the Sunday 20:00 PT weekly household radar idempotently (zero LLM calls)."""
    effective_tz = tz_name or (getattr(config, "timezone", None) or "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()
    iso_year, iso_week, _ = dt.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"

    eff_lookahead_days = max(
        1,
        int(
            lookahead_days
            if lookahead_days is not None
            else getattr(config, "weekly_digest_lookahead_days", 7)
        ),
    )
    eff_renewal_days = max(
        1,
        int(
            renewal_days
            if renewal_days is not None
            else getattr(config, "weekly_digest_renewal_days", 30)
        ),
    )

    calendar_lookahead = fetch_calendar_lookahead(
        now_ts=ts,
        tz_name=effective_tz,
        horizon_hours=eff_lookahead_days * 24,
        config=config,
        calendar_client=calendar_client,
    )

    resolved_reminders_path = (
        reminders_path
        if reminders_path is not None
        else (getattr(config, "reminders_path", None) if config is not None else None)
    )
    resolved_state_dir = getattr(config, "state_dir", None) if config is not None else None
    fired_ids: list[str] = []
    if resolved_state_dir is not None and resolved_reminders_path is not None:
        fired_ids = list(
            load_dated_reminders_state(
                resolved_state_dir,
                reminders_path=resolved_reminders_path,
            ).get("fired_ids")
            or ()
        )
    upcoming_renewals = scan_upcoming_renewals(
        resolved_reminders_path,
        now=ts,
        days=eff_renewal_days,
        tz_name=effective_tz,
        fired_ids=fired_ids,
    )

    resolved_birthdays_csv = (
        birthdays_csv_path
        if birthdays_csv_path is not None
        else (getattr(config, "birthdays_csv_path", None) if config is not None else None)
    )
    resolved_friends_csv = (
        friends_csv_path
        if friends_csv_path is not None
        else (getattr(config, "friends_csv_path", None) if config is not None else None)
    )
    birthday_items = scan_upcoming_birthdays(
        birthdays_csv_path=resolved_birthdays_csv,
        friends_csv_path=resolved_friends_csv,
        now=ts,
        days=eff_renewal_days,
        tz_name=effective_tz,
    )

    anniversary_lookahead = (
        calendar_lookahead
        if eff_renewal_days <= eff_lookahead_days and calendar_lookahead is not None
        else fetch_calendar_lookahead(
            now_ts=ts,
            tz_name=effective_tz,
            horizon_hours=eff_renewal_days * 24,
            config=config,
            calendar_client=calendar_client,
        )
    )
    start_date = dt.date()
    end_date = start_date + timedelta(days=eff_renewal_days)
    anniversary_items = _extract_calendar_anniversaries(
        anniversary_lookahead,
        start_date=start_date,
        end_date=end_date,
    )

    combined_milestones: list[dict[str, Any]] = []
    seen_milestones: set[tuple[str, str]] = set()
    for entry in (*birthday_items, *anniversary_items):
        key = (str(entry.get("date") or ""), str(entry.get("label") or "").lower())
        if key not in seen_milestones:
            seen_milestones.add(key)
            combined_milestones.append(entry)
    combined_milestones.sort(key=lambda item: (str(item.get("date") or ""), str(item.get("label") or "").lower()))

    cal_events = list((calendar_lookahead or {}).get("events") or [])
    if skip_if_empty and not cal_events and not upcoming_renewals and not combined_milestones:
        return None

    payload_dict: dict[str, Any] = {
        "type": "weekly_proactive_digest",
        "date": date_str,
        "week_id": week_id,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "lookahead_days": eff_lookahead_days,
        "renewal_days": eff_renewal_days,
        "upcoming_renewals": upcoming_renewals,
        "upcoming_birthdays_and_anniversaries": combined_milestones,
    }
    if calendar_lookahead is not None:
        payload_dict["calendar_lookahead"] = calendar_lookahead

    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="weekly-proactive-digest",
        target_tag="timer/weekly-proactive-digest",
        external_id=f"weekly-proactive-digest-{week_id}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


LEGACY_SUPERSEDED_SCHEDULE_JOB_IDS: tuple[str, ...] = (
    "nightly_triage",
    "marketing_sweep",
    "dated_reminders",
    "weekly_proactive_digest",
    "daily_birthday_reminder",
    "weekly_social_last_seen_review",
    "monthly_core_friends_reconnect",
)


def _invoke_provider(provider: Callable[..., Any], *args: Any) -> Any:
    try:
        sig = inspect.signature(provider)
    except (TypeError, ValueError):
        return provider(*args)
    params = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return provider(*args)
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return provider(*args[: len(positional)])


def _read_csv_rows(csv_path: Path | str | None) -> list[dict[str, str]]:
    if csv_path is None:
        return []
    path = Path(csv_path)
    if not path.is_file():
        return []
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return [dict(row) for row in csv.DictReader(handle)]
    except (OSError, csv.Error, ValueError):
        logger.warning("Failed reading CSV at %s", path, exc_info=True)
        return []


def _scan_today_birthdays(
    *,
    target_date: date,
    friends_csv_path: Path | str | None = None,
    birthdays_csv_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    target_md = (target_date.month, target_date.day)
    results: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    friends_rows = _read_csv_rows(friends_csv_path)
    if friends_rows:
        try:
            from tools.birthday_reminder import find_partner as _find_bday_partner
        except (ImportError, OSError, RuntimeError, ValueError):
            _find_bday_partner = None

        for row in friends_rows:
            name = " ".join(str(row.get("Name") or "").split()).strip()
            md = _parse_month_day(row.get("Birthday"))
            if not name or md != target_md:
                continue
            key = name.lower()
            if key in seen_names:
                continue
            seen_names.add(key)

            raw_partner = str(row.get("Partner") or "").strip()
            partner = re.sub(r"\(.*?\)", "", raw_partner).strip() if raw_partner else ""
            if not partner and _find_bday_partner is not None:
                try:
                    partner = str(_find_bday_partner(row, friends_rows) or "").strip()
                except (TypeError, ValueError, KeyError, AttributeError, re.error):
                    partner = ""

            results.append(
                {
                    "name": name,
                    "birthday": str(row.get("Birthday") or "").strip(),
                    "partner": partner,
                    "phone": str(row.get("Phone Number") or "").strip(),
                    "notes": _clean_capped_text(
                        row.get("Notes & Connections") or "",
                        max_chars=240,
                    ),
                    "source": "friends_csv",
                }
            )

    contacts_rows = _read_csv_rows(birthdays_csv_path)
    for row in contacts_rows:
        name = " ".join(str(row.get("Name") or "").split()).strip()
        md = _parse_month_day(row.get("Birthday"))
        if not name or md != target_md:
            continue
        key = name.lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        results.append(
            {
                "name": name,
                "birthday": str(row.get("Birthday") or "").strip(),
                "partner": "",
                "phone": str(row.get("Phone Number") or "").strip(),
                "notes": "",
                "source": "contacts_csv",
            }
        )

    return results


def enqueue_birthday_reminder(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    friends_csv_path: Path | str | None = None,
    birthdays_csv_path: Path | str | None = None,
    config: BriefConfig | None = None,
    data_provider: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue today's birthday reminder event idempotently (zero LLM calls)."""
    effective_tz = tz_name or (getattr(config, "timezone", None) or "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    if data_provider is not None:
        raw_entries = _invoke_provider(data_provider, dt.date()) or ()
        birthdays: list[dict[str, Any]] = []
        for entry in raw_entries:
            if not isinstance(entry, Mapping):
                continue
            name = " ".join(str(entry.get("name") or entry.get("Name") or "").split()).strip()
            if not name:
                continue
            birthdays.append(
                {
                    "name": name,
                    "birthday": str(entry.get("birthday") or entry.get("Birthday") or "").strip(),
                    "partner": str(entry.get("partner") or entry.get("Partner") or "").strip(),
                    "phone": str(entry.get("phone") or entry.get("Phone Number") or "").strip(),
                    "notes": _clean_capped_text(
                        entry.get("notes") or entry.get("Notes & Connections") or "",
                        max_chars=240,
                    ),
                    "source": str(entry.get("source") or "provider").strip(),
                }
            )
    else:
        resolved_friends_csv = (
            friends_csv_path
            if friends_csv_path is not None
            else (getattr(config, "friends_csv_path", None) if config is not None else None)
        )
        resolved_birthdays_csv = (
            birthdays_csv_path
            if birthdays_csv_path is not None
            else (getattr(config, "birthdays_csv_path", None) if config is not None else None)
        )
        birthdays = _scan_today_birthdays(
            target_date=dt.date(),
            friends_csv_path=resolved_friends_csv,
            birthdays_csv_path=resolved_birthdays_csv,
        )

    if skip_if_empty and not birthdays:
        return None

    payload_dict: dict[str, Any] = {
        "type": "birthday_reminder",
        "date": date_str,
        "display_date": dt.strftime("%A, %B %d"),
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "count": len(birthdays),
        "birthdays": birthdays,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="birthday-reminder",
        target_tag="timer/birthday-reminder",
        external_id=f"birthday-reminder-{date_str}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


def _extract_event_date_iso(ev: Mapping[str, Any]) -> str:
    raw_start = ev.get("start")
    if isinstance(raw_start, Mapping):
        raw_val = str(raw_start.get("dateTime") or raw_start.get("date") or "").strip()
    else:
        raw_val = str(raw_start or "").strip()
    return raw_val[:10] if len(raw_val) >= 10 else ""


def _extract_event_attendee_tokens(ev: Mapping[str, Any]) -> list[str]:
    raw_attendees = ev.get("attendees")
    if not isinstance(raw_attendees, list):
        return []
    tokens: list[str] = []
    for att in raw_attendees:
        if isinstance(att, Mapping):
            val = str(att.get("displayName") or att.get("email") or "").strip()
        else:
            val = str(att or "").strip()
        if val:
            tokens.append(val)
    return tokens


def _scan_social_last_seen_candidates(
    *,
    contacts: list[dict[str, str]],
    events: Sequence[Mapping[str, Any]],
    messages: Sequence[Mapping[str, Any]],
    conv_participants: Mapping[str, Any],
    now_dt: datetime,
) -> list[dict[str, Any]]:
    if not contacts:
        return []

    from tools.social_last_seen_review import (
        HOUSEHOLD_MEMBERS,
        ROUTINE_SKIP_KEYWORDS,
        build_contact_indexes,
        is_date_newer,
        normalize_phone,
    )

    phone_map, _email_map, name_map = build_contact_indexes(contacts)
    detected_by_person: dict[str, dict[str, Any]] = {}

    def _record_interaction(
        person_dict: Mapping[str, Any],
        event_date: str,
        source: str,
        summary: str,
        location: str = "",
    ) -> None:
        name = str(person_dict.get("Name") or "").strip()
        if not name or name in HOUSEHOLD_MEMBERS:
            return
        curr_last_seen = str(person_dict.get("Last Seen") or "").strip() or "-"
        entry = detected_by_person.get(name)
        if entry is None:
            entry = {
                "name": name,
                "current_last_seen": curr_last_seen,
                "latest_date": event_date,
                "interactions": [],
            }
            detected_by_person[name] = entry
        entry["latest_date"] = max(entry["latest_date"], event_date)
        entry["interactions"].append(
            {
                "date": event_date,
                "source": source,
                "summary": summary,
                "location": location,
            }
        )

    skip_re = re.compile(
        r"\b(?:" + "|".join(re.escape(kw) for kw in ROUTINE_SKIP_KEYWORDS) + r")\b",
        re.IGNORECASE,
    )

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        summary = " ".join(str(ev.get("summary") or "").split()).strip()
        desc = _clean_capped_text(
            ev.get("description") or ev.get("description_snippet") or "",
            max_chars=240,
        )
        loc = " ".join(str(ev.get("location") or "").split()).strip()
        attendees = _extract_event_attendee_tokens(ev)
        event_date = _extract_event_date_iso(ev)
        if not event_date:
            continue
        full_text = f"{summary} {desc} {loc} {' '.join(attendees)}".lower()
        if skip_re.search(full_text):
            continue

        for person in contacts:
            name = str(person.get("Name") or "").strip()
            if not name or name in HOUSEHOLD_MEMBERS:
                continue
            name_clean = re.sub(r"\(.*?\)", "", name).strip().lower()
            name_clean = name_clean.replace("née allen", "").replace("'", "").strip()
            tokens = [t for t in name_clean.split() if len(t) > 2]
            email_addr = str(person.get("Email Address") or "").strip().lower()
            matched = bool(
                (name_clean and name_clean in full_text)
                or (len(tokens) >= 2 and all(t in full_text for t in tokens))
                or (email_addr and email_addr in full_text)
            )
            if matched:
                _record_interaction(
                    person,
                    event_date,
                    "Calendar",
                    summary or "Calendar Event",
                    location=loc,
                )

    msg_aggregates: dict[tuple[str, str], dict[str, Any]] = {}
    for msg in messages:
        if not isinstance(msg, Mapping):
            continue
        sname = str(msg.get("SenderName") or "").strip()
        snum = normalize_phone(str(msg.get("SenderNumber") or ""))
        cid = str(msg.get("ConversationID") or "")
        is_from_me = bool(msg.get("IsFromMe", False))
        ts_ms = msg.get("TimestampMS") or 0
        msg_dt = (
            datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=now_dt.tzinfo)
            if ts_ms
            else now_dt
        )
        msg_date = msg_dt.strftime("%Y-%m-%d")
        body = str(msg.get("Body") or "").strip()
        if re.search(r"\b\d{4,8}\b", body) and any(
            w in body.lower() for w in ("code", "verification", "pin", "sudo")
        ):
            body = "[REDACTED 2FA]"

        matched_contacts: list[dict[str, str]] = []
        if not is_from_me:
            if snum in phone_map:
                matched_contacts.append(phone_map[snum])
            elif sname:
                sname_clean = re.sub(r"\(.*?\)", "", sname).strip().lower()
                for cname_clean, contact in name_map.items():
                    cname_tokens = [tok for tok in cname_clean.split() if len(tok) > 2]
                    if cname_clean in sname_clean or (
                        len(cname_tokens) >= 2 and all(tok in sname_clean for tok in cname_tokens)
                    ):
                        matched_contacts.append(contact)
                        break
        else:
            thread_info = conv_participants.get(cid)
            if isinstance(thread_info, Mapping):
                for part in thread_info.get("participants") or ():
                    if not isinstance(part, Mapping):
                        continue
                    pnum = normalize_phone(str(part.get("number") or ""))
                    pname = str(part.get("name") or "").strip()
                    if pnum in phone_map:
                        matched_contacts.append(phone_map[pnum])
                    elif pname:
                        pname_clean = re.sub(r"\(.*?\)", "", pname).strip().lower()
                        for cname_clean, contact in name_map.items():
                            cname_tokens = [tok for tok in cname_clean.split() if len(tok) > 2]
                            if cname_clean in pname_clean or (
                                len(cname_tokens) >= 2
                                and all(tok in pname_clean for tok in cname_tokens)
                            ):
                                matched_contacts.append(contact)
                                break

        for person in matched_contacts:
            pname = str(person.get("Name") or "").strip()
            if not pname or pname in HOUSEHOLD_MEMBERS:
                continue
            key = (pname, msg_date)
            agg = msg_aggregates.get(key)
            if agg is None:
                agg = {"person": person, "date": msg_date, "count": 0, "sample": ""}
                msg_aggregates[key] = agg
            agg["count"] += 1
            if body and not agg["sample"] and not body.startswith("http"):
                agg["sample"] = _clean_capped_text(body, max_chars=80)

    for (_pname, msg_date), agg in msg_aggregates.items():
        sample_txt = f': "{agg["sample"]}"' if agg["sample"] else ""
        cnt_txt = f" ({agg['count']} msgs)" if agg["count"] > 1 else ""
        _record_interaction(
            agg["person"],
            msg_date,
            "Text Message",
            f"Text message exchange{cnt_txt}{sample_txt}",
        )

    candidates: list[dict[str, Any]] = []
    for pname, item in detected_by_person.items():
        curr_last_seen = item["current_last_seen"]
        latest_date = item["latest_date"]
        if not is_date_newer(latest_date, curr_last_seen):
            continue
        primary = item["interactions"][-1]
        for inter in item["interactions"]:
            if inter["date"] == latest_date:
                primary = inter
                if inter["source"] == "Calendar":
                    break
        candidates.append(
            {
                "name": pname,
                "current_last_seen": curr_last_seen,
                "proposed_last_seen": latest_date,
                "event_summary": primary.get("summary", ""),
                "event_date": latest_date,
                "location": primary.get("location", ""),
                "source": primary.get("source", "Interaction"),
                "interactions": item["interactions"],
            }
        )

    candidates.sort(key=lambda c: (c["proposed_last_seen"], c["name"]), reverse=True)
    return candidates


def enqueue_social_last_seen_review(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    friends_csv_path: Path | str | None = None,
    config: BriefConfig | None = None,
    calendar_client: Any | None = None,
    lookback_days: int | None = None,
    calendar_events_provider: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
    text_messages_provider: Callable[..., tuple[Sequence[Mapping[str, Any]], Mapping[str, Any]]]
    | None = None,
    data_provider: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue weekly social/last-seen review candidates idempotently (zero LLM calls)."""
    effective_tz = tz_name or (getattr(config, "timezone", None) or "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()
    iso_year, iso_week, _ = dt.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    eff_lookback = max(
        1,
        int(
            lookback_days
            if lookback_days is not None
            else getattr(config, "social_review_lookback_days", 7)
        ),
    )

    if data_provider is not None:
        raw_candidates = _invoke_provider(data_provider, eff_lookback, dt.date()) or ()
        candidates = [dict(c) for c in raw_candidates if isinstance(c, Mapping)]
    else:
        resolved_friends_csv = (
            friends_csv_path
            if friends_csv_path is not None
            else (getattr(config, "friends_csv_path", None) if config is not None else None)
        )
        contacts = _read_csv_rows(resolved_friends_csv)
        if not contacts:
            candidates = []
        else:
            if calendar_events_provider is not None:
                events = list(_invoke_provider(calendar_events_provider, eff_lookback) or ())
            else:
                window_res = _fetch_calendar_window_items(
                    start_ts=ts - (float(eff_lookback) * 86400.0),
                    end_ts=ts,
                    tz_name=effective_tz,
                    config=config,
                    calendar_client=calendar_client,
                    label="social_review",
                )
                events = [ev for _cid, _ctx, ev in window_res[1]] if window_res is not None else []

            if text_messages_provider is not None:
                raw_texts = _invoke_provider(text_messages_provider, eff_lookback)
                messages, conv_participants = (
                    raw_texts if isinstance(raw_texts, tuple) and len(raw_texts) == 2 else ([], {})
                )
            else:
                messages, conv_participants = ([], {})

            candidates = _scan_social_last_seen_candidates(
                contacts=contacts,
                events=events,
                messages=messages,
                conv_participants=conv_participants,
                now_dt=dt,
            )

    if skip_if_empty and not candidates:
        return None

    payload_dict: dict[str, Any] = {
        "type": "social_last_seen_review",
        "date": date_str,
        "week_id": week_id,
        "lookback_days": eff_lookback,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "count": len(candidates),
        "candidates": candidates,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="social-last-seen",
        target_tag="timer/social-last-seen",
        external_id=f"social-last-seen-{week_id}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


def _scan_core_friends_unseen(
    *,
    contacts: list[dict[str, str]],
    ref_date: date,
    stale_weeks: int,
) -> list[dict[str, Any]]:
    if not contacts:
        return []

    from tools.core_friends_reminder import (
        HOUSEHOLD_MEMBERS,
        find_partner,
        format_couple_display_name,
        parse_last_seen_date,
    )

    cutoff_days = max(1, int(stale_weeks)) * 7
    cutoff_date = ref_date - timedelta(days=cutoff_days)
    qualifying: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for person in contacts:
        name = str(person.get("Name") or "").strip()
        if not name or name in HOUSEHOLD_MEMBERS or name in seen_names:
            continue
        is_core = str(person.get("Core") or "").strip().upper() == "TRUE"
        out_of_town = str(person.get("Out of Town") or "").strip().upper() == "TRUE"
        if not is_core or out_of_town:
            continue

        partner = find_partner(person, contacts)
        partner_name = str(partner.get("Name") or "").strip() if partner else ""
        seen_names.add(name)
        if partner_name:
            seen_names.add(partner_name)

        raw_last_seen = str(person.get("Last Seen") or "").strip()
        ls_date = parse_last_seen_date(raw_last_seen)
        if partner:
            p_last_seen = str(partner.get("Last Seen") or "").strip()
            p_ls_date = parse_last_seen_date(p_last_seen)
            if ls_date is None and p_ls_date is not None:
                ls_date = p_ls_date
                raw_last_seen = p_last_seen

        display_name = format_couple_display_name(person, partner)
        if ls_date is None:
            qualifying.append(
                {
                    "name": name,
                    "partner_name": partner_name,
                    "display_name": display_name,
                    "last_seen_raw": raw_last_seen or "-",
                    "last_seen_date": None,
                    "days_ago": 9999,
                    "weeks_ago": None,
                    "phone": str(person.get("Phone Number") or "").strip(),
                    "email": str(person.get("Email Address") or "").strip(),
                    "notes": _clean_capped_text(
                        person.get("Notes & Connections") or "",
                        max_chars=240,
                    ),
                }
            )
        elif ls_date <= cutoff_date:
            days_ago = (ref_date - ls_date).days
            weeks_ago = round(days_ago / 7.0, 1)
            qualifying.append(
                {
                    "name": name,
                    "partner_name": partner_name,
                    "display_name": display_name,
                    "last_seen_raw": raw_last_seen,
                    "last_seen_date": ls_date.isoformat(),
                    "days_ago": days_ago,
                    "weeks_ago": weeks_ago,
                    "phone": str(person.get("Phone Number") or "").strip(),
                    "email": str(person.get("Email Address") or "").strip(),
                    "notes": _clean_capped_text(
                        person.get("Notes & Connections") or "",
                        max_chars=240,
                    ),
                }
            )

    qualifying.sort(key=lambda item: (-int(item["days_ago"]), str(item["display_name"]).lower()))
    return qualifying


def enqueue_core_friends_reconnect(
    queue: BriefQueue,
    now: float | datetime | None = None,
    *,
    tz_name: str = "America/Los_Angeles",
    friends_csv_path: Path | str | None = None,
    stale_weeks: int | None = None,
    config: BriefConfig | None = None,
    data_provider: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
    skip_if_empty: bool = True,
) -> int | None:
    """Enqueue monthly core-friends reconnect nudge idempotently (zero LLM calls)."""
    effective_tz = tz_name or (getattr(config, "timezone", None) or "America/Los_Angeles")
    dt = _resolve_pt_datetime(now, tz_name=effective_tz)
    date_str = dt.strftime("%Y-%m-%d")
    month_id = dt.strftime("%Y-%m")
    ts = dt.timestamp()
    eff_weeks = max(
        1,
        int(
            stale_weeks
            if stale_weeks is not None
            else getattr(config, "core_friends_stale_weeks", 8)
        ),
    )

    if data_provider is not None:
        raw_friends = _invoke_provider(data_provider, dt.date(), eff_weeks) or ()
        qualifying = [dict(item) for item in raw_friends if isinstance(item, Mapping)]
    else:
        resolved_friends_csv = (
            friends_csv_path
            if friends_csv_path is not None
            else (getattr(config, "friends_csv_path", None) if config is not None else None)
        )
        contacts = _read_csv_rows(resolved_friends_csv)
        qualifying = _scan_core_friends_unseen(
            contacts=contacts,
            ref_date=dt.date(),
            stale_weeks=eff_weeks,
        )

    if skip_if_empty and not qualifying:
        return None

    payload_dict: dict[str, Any] = {
        "type": "core_friends_reconnect",
        "date": date_str,
        "month_id": month_id,
        "stale_weeks": eff_weeks,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
        "count": len(qualifying),
        "friends": qualifying,
    }
    payload = json.dumps(payload_dict, sort_keys=True)
    return queue.enqueue_event(
        source="timer",
        key="core-friends-reconnect",
        target_tag="timer/core-friends-reconnect",
        external_id=f"core-friends-reconnect-{month_id}",
        sender="brief-timer",
        body=payload,
        received_at=ts,
    )


def disable_legacy_schedule_jobs(
    schedule_path: Path | str,
    *,
    job_ids: Iterable[str] = LEGACY_SUPERSEDED_SCHEDULE_JOB_IDS,
) -> dict[str, Any]:
    """Idempotently set `enabled=false` on superseded jobs in `schedule.json` atomically."""
    path = Path(schedule_path)
    if not path.is_file():
        raise FileNotFoundError(f"Schedule file not found: {path}")

    target_ids: list[str] = []
    seen_targets: set[str] = set()
    for raw_id in job_ids:
        cleaned = str(raw_id or "").strip()
        if cleaned and cleaned not in seen_targets:
            seen_targets.add(cleaned)
            target_ids.append(cleaned)

    with _state_file_lock(path.parent, f".{path.name}.lock"):
        raw_text = path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
        if isinstance(parsed, list):
            jobs = parsed
            container: Any = jobs
        elif isinstance(parsed, dict) and isinstance(parsed.get("jobs"), list):
            jobs = parsed["jobs"]
            container = parsed
        else:
            raise TypeError(
                f"Expected schedule JSON at {path} to be a list or an object with a 'jobs' list"
            )

        disabled: list[str] = []
        already_disabled: list[str] = []
        found_set: set[str] = set()

        for entry in jobs:
            if not isinstance(entry, dict):
                continue
            jid = str(entry.get("id") or "").strip()
            if jid not in seen_targets:
                continue
            found_set.add(jid)
            if entry.get("enabled") is False:
                already_disabled.append(jid)
            else:
                entry["enabled"] = False
                disabled.append(jid)

        if disabled:
            tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
            serialized = json.dumps(container, indent=2, ensure_ascii=False) + "\n"
            try:
                with tmp_path.open("w", encoding="utf-8") as handle:
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        found = [jid for jid in target_ids if jid in found_set]
        missing = [jid for jid in target_ids if jid not in found_set]
        return {
            "path": str(path),
            "changed": bool(disabled),
            "disabled": disabled,
            "already_disabled": already_disabled,
            "found": found,
            "missing": missing,
            "total_jobs": len(jobs),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enqueue scheduled BRIEF timer events.")
    parser.add_argument(
        "kind",
        choices=(
            "morning-brief",
            "morning-inbox-sweep",
            "daily-review",
            "evening-radar",
            "marketing-sweep",
            "dated-reminders",
            "weekly-proactive-digest",
            "birthday-reminder",
            "social-last-seen",
            "core-friends-reconnect",
            "disable-legacy-schedule",
            "both",
        ),
        help="Which timer event or maintenance action to execute.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional BriefConfig TOML path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override state directory.")
    parser.add_argument("--memory-dir", type=Path, default=None, help="Override memory directory.")
    parser.add_argument(
        "--schedule-path",
        type=Path,
        default=_REPO_ROOT / "data" / "schedule.json",
        help="Path to legacy data/schedule.json for disable-legacy-schedule.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force periodic timer evaluation (bypass interval checks where supported).",
    )
    args = parser.parse_args(argv)

    if args.kind == "disable-legacy-schedule":
        summary = disable_legacy_schedule_jobs(args.schedule_path)
        print(json.dumps(summary, sort_keys=True))
        return 0

    cfg = BriefConfig.load(
        config_path=args.config,
        state_dir=args.state_dir,
        memory_dir=args.memory_dir,
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    now_ts = time.time()

    enqueued: dict[str, int | None] = {}
    if args.kind in ("morning-brief", "both"):
        enqueued["morning_brief"] = enqueue_morning_brief(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            task_dir=cfg.task_dir,
            personal_tasks_path=cfg.personal_tasks_path,
            config=cfg,
        )
    if args.kind == "morning-inbox-sweep":
        enqueued["morning_inbox_sweep"] = enqueue_morning_inbox_sweep(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )
    if args.kind in ("daily-review", "both"):
        gate_store = None
        if cfg.gate_db_path.is_file():
            from tools.brief.gate import BriefGateStore

            gate_store = BriefGateStore(cfg.gate_db_path)
            gate_store.init_db()
        enqueued["daily_review"] = enqueue_daily_review(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            task_dir=cfg.task_dir,
            personal_tasks_path=cfg.personal_tasks_path,
            gate_store=gate_store,
            config=cfg,
            skip_if_empty=cfg.skip_empty_daily_review,
        )
    if args.kind == "evening-radar":
        enqueued["evening_radar"] = enqueue_evening_radar(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
            include_inbox=cfg.evening_radar_include_inbox,
        )
    if args.kind == "marketing-sweep":
        enqueued["marketing_sweep"] = enqueue_marketing_sweep(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
            force=bool(args.force),
        )
    if args.kind == "dated-reminders":
        enqueued["dated_reminders"] = enqueue_dated_reminders(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )
    if args.kind == "weekly-proactive-digest":
        enqueued["weekly_proactive_digest"] = enqueue_weekly_proactive_digest(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )
    if args.kind == "birthday-reminder":
        enqueued["birthday_reminder"] = enqueue_birthday_reminder(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )
    if args.kind == "social-last-seen":
        enqueued["social_last_seen_review"] = enqueue_social_last_seen_review(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )
    if args.kind == "core-friends-reconnect":
        enqueued["core_friends_reconnect"] = enqueue_core_friends_reconnect(
            queue,
            now=now_ts,
            tz_name=cfg.timezone,
            config=cfg,
        )

    print(json.dumps(enqueued, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
