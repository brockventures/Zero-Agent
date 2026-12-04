"""Idempotent, zero-LLM timer event producers for BRIEF."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.brief.config import BriefConfig
from tools.brief.queue import BriefQueue
from tools.brief.tasks import (
    merge_personal_tasks_into_scan,
    scan_personal_tasks,
    scan_tasks_for_daily_review,
)
from tools.brief.watchers import (
    CALENDAR_API_BASE,
    DEFAULT_GOOGLE_OAUTH_PATH,
    GoogleReadonlyApiClient,
    _extract_html_text,
    _format_calendar_when,
    _format_pt_timestamp,
    _format_utc_iso,
    _is_self_declined,
    _parse_calendar_iso_datetime,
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


def _format_description_snippet(raw: Any, *, max_chars: int = 240) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = _extract_html_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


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
def _rollup_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".delivery_rollup.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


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

    client = calendar_client
    if client is None:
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
            client = GoogleReadonlyApiClient(config=config)
        except Exception:
            logger.warning("BRIEF lookahead failed to initialize read-only calendar client", exc_info=True)
            return None

    if config is not None:
        primary_ids = [str(cid).strip() for cid in config.calendar_ids if str(cid).strip()]
        context_ids = [str(cid).strip() for cid in config.context_calendar_ids if str(cid).strip()]
    else:
        primary_ids = []
        context_ids = []

    context_set = set(context_ids)
    calendar_ids = list(dict.fromkeys([*primary_ids, *context_ids])) or ["primary"]

    start_ts = float(now_ts)
    end_ts = start_ts + (float(effective_horizon) * 3600.0)
    time_min = _format_utc_iso(datetime.fromtimestamp(start_ts, tz=UTC))
    time_max = _format_utc_iso(datetime.fromtimestamp(end_ts, tz=UTC))

    calendars_scanned: list[str] = []
    collected: list[tuple[tuple[float, int, str], dict[str, Any]]] = []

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
            logger.warning("BRIEF calendar lookahead failed for calendar %s", cal_id, exc_info=True)
            continue

        calendars_scanned.append(cal_id)
        is_ctx = cal_id in context_set
        for ev in cal_items:
            if str(ev.get("status") or "").strip().lower() == "cancelled":
                continue
            if _is_self_declined(ev):
                continue
            normalized = _normalize_lookahead_event(
                ev,
                cal_id=cal_id,
                is_context_calendar=is_ctx,
                tz_name=effective_tz,
            )
            sort_key = _resolve_event_sort_key(ev, effective_tz)
            collected.append((sort_key, normalized))

    if not calendars_scanned:
        return None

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
    lookahead_hours: int = 30,
    skip_if_no_events: bool = True,
) -> int | None:
    """Enqueue today's evening calendar radar timer event idempotently (zero LLM calls)."""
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
    if (
        skip_if_no_events
        and calendar_lookahead is not None
        and int(calendar_lookahead.get("event_count") or 0) == 0
    ):
        return None

    payload_dict: dict[str, Any] = {
        "type": "evening_radar",
        "date": date_str,
        "triggered_at_pt": f"{dt.strftime('%Y-%m-%d %H:%M')} PT",
    }
    if calendar_lookahead is not None:
        payload_dict["calendar_lookahead"] = calendar_lookahead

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enqueue scheduled BRIEF timer events.")
    parser.add_argument(
        "kind",
        choices=("morning-brief", "daily-review", "evening-radar", "both"),
        help="Which timer event to enqueue.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional BriefConfig TOML path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override state directory.")
    parser.add_argument("--memory-dir", type=Path, default=None, help="Override memory directory.")
    args = parser.parse_args(argv)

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
        )

    print(json.dumps(enqueued, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
