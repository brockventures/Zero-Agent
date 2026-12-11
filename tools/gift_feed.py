#!/usr/bin/env python3
"""Private LAN Family Christmas Gift Feed storage, CLI, and single-page web UI.

Served at https://zero.brock.ventures/gifts behind ZeroHealthHandler admin auth.
Persists curated gift rounds, thumbs up/down/purchased votes, feedback notes,
and per-recipient budgets/notes atomically to /workspace/data/gift_feed.json.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import tempfile
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

DEFAULT_DATA_PATH = Path("/workspace/data/gift_feed.json")
DEFAULT_RECIPIENTS: tuple[str, ...] = (
    "Emily",
    "Rosie",
    "Isaac",
    "Genevieve",
    "Mom",
    "GG Dita",
    "Kara",
)
VALID_VOTES: frozenset[str | None] = frozenset({None, "up", "down", "purchased"})
_VOTE_UNSET = "__VOTE_UNSET__"
_FEED_LOCK = threading.Lock()


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def resolve_data_path(data_path: str | Path | None = None) -> Path:
    """Resolve gift feed JSON path from explicit arg, GIFT_FEED_DATA_PATH env, or default."""
    if data_path is not None:
        return Path(data_path)
    env_path = os.environ.get("GIFT_FEED_DATA_PATH", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_DATA_PATH


def _default_recipient_entry(name: str) -> dict[str, Any]:
    return {"name": name, "budget": None, "notes": ""}


def _empty_feed() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": _utc_now_iso(),
        "recipients": {name: _default_recipient_entry(name) for name in DEFAULT_RECIPIENTS},
        "items": [],
        "pending_requests": {},
    }


def _parse_budget(raw_budget: Any) -> float | str | None:
    if raw_budget is None:
        return None
    if isinstance(raw_budget, bool):
        raise TypeError("Budget cannot be a boolean")
    if isinstance(raw_budget, (int, float)):
        if raw_budget < 0:
            raise ValueError("Budget cannot be negative")
        return int(raw_budget) if float(raw_budget).is_integer() else round(float(raw_budget), 2)
    if isinstance(raw_budget, str):
        cleaned = raw_budget.strip()
        if not cleaned:
            return None
        numeric_candidate = cleaned.lstrip("$~ ").replace(",", "")
        try:
            val = float(numeric_candidate)
        except ValueError:
            return cleaned
        if val < 0:
            raise ValueError("Budget cannot be negative")
        return int(val) if val.is_integer() else round(val, 2)
    raise TypeError(f"Unsupported budget type: {type(raw_budget).__name__}")


def _parse_numeric_amount(raw_val: Any) -> float | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        return float(raw_val)
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if not cleaned:
            return None
        m = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?", cleaned)
        if not m:
            return None
        try:
            return float(m.group(0).replace(",", ""))
        except ValueError:
            return None
    return None


def _normalize_price(raw_price: Any) -> float | int | str | None:
    if raw_price is None or raw_price == "":
        return None
    if isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        return int(raw_price) if float(raw_price).is_integer() else round(float(raw_price), 2)
    if isinstance(raw_price, str):
        cleaned = raw_price.strip()
        if not cleaned:
            return None
        plain_num = cleaned.lstrip("$").replace(",", "").strip()
        try:
            val = float(plain_num)
            return int(val) if val.is_integer() else round(val, 2)
        except ValueError:
            return cleaned
    return str(raw_price).strip() or None


def _canonical_recipient_name(name: str, existing_recipients: dict[str, Any]) -> str:
    stripped = str(name or "").strip()
    if not stripped:
        raise ValueError("Recipient name cannot be empty")
    lower = stripped.lower()
    for existing in existing_recipients:
        if existing.lower() == lower:
            return existing
    for default_name in DEFAULT_RECIPIENTS:
        if default_name.lower() == lower:
            return default_name
    return stripped


def _normalize_vote(raw_vote: Any) -> str | None:
    if raw_vote is None or raw_vote == "":
        return None
    if not isinstance(raw_vote, str):
        raise TypeError(f"Invalid vote value: {raw_vote!r}")
    norm = raw_vote.strip().lower()
    if norm in ("none", "null", "unrated"):
        return None
    if norm not in ("up", "down", "purchased"):
        raise ValueError(f"Invalid vote value: {raw_vote!r}. Must be one of: null, 'up', 'down', 'purchased'")
    return norm


def _normalize_item(raw_item: dict[str, Any], recipients: dict[str, Any], existing_item: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(raw_item, dict):
        raise TypeError("Gift item must be a dict")
    raw_recipient = raw_item.get("recipient") or (existing_item or {}).get("recipient") or ""
    recipient = _canonical_recipient_name(str(raw_recipient), recipients)
    if recipient not in recipients:
        recipients[recipient] = _default_recipient_entry(recipient)

    raw_title = raw_item.get("title") if "title" in raw_item else (existing_item or {}).get("title")
    title = str(raw_title or "").strip()
    if not title:
        raise ValueError("Gift item title cannot be empty")

    raw_id = raw_item.get("id") or (existing_item or {}).get("id")
    item_id = str(raw_id).strip() if raw_id else f"gift-{uuid.uuid4().hex[:10]}"

    vote = (existing_item or {}).get("vote")
    if "vote" in raw_item:
        vote = _normalize_vote(raw_item.get("vote"))

    feedback_note = (existing_item or {}).get("feedback_note", "")
    if "feedback_note" in raw_item and raw_item.get("feedback_note") is not None:
        feedback_note = str(raw_item.get("feedback_note")).strip()

    raw_round = raw_item.get("round", (existing_item or {}).get("round", 1))
    try:
        round_val: int | str = int(raw_round)
    except (TypeError, ValueError):
        round_val = str(raw_round or 1).strip() or 1

    price_val = _normalize_price(raw_item["price"]) if "price" in raw_item else (existing_item or {}).get("price")

    return {
        "id": item_id,
        "recipient": recipient,
        "title": title,
        "price": price_val,
        "source": str(raw_item.get("source", (existing_item or {}).get("source", "")) or "").strip(),
        "url": str(raw_item.get("url", (existing_item or {}).get("url", "")) or "").strip(),
        "image_url": str(raw_item.get("image_url", (existing_item or {}).get("image_url", "")) or "").strip(),
        "why": str(raw_item.get("why", (existing_item or {}).get("why", "")) or "").strip(),
        "round": round_val,
        "vote": vote,
        "feedback_note": feedback_note,
        "updated_at": str(raw_item.get("updated_at") or _utc_now_iso()),
    }


def _normalize_feed(raw_data: Any) -> dict[str, Any]:
    feed = _empty_feed()
    if not isinstance(raw_data, dict):
        return feed

    if raw_data.get("version") is not None:
        feed["version"] = raw_data["version"]
    if raw_data.get("updated_at"):
        feed["updated_at"] = str(raw_data["updated_at"])

    raw_recipients = raw_data.get("recipients")
    if isinstance(raw_recipients, dict):
        for r_name, r_info in raw_recipients.items():
            canon = _canonical_recipient_name(str(r_name), feed["recipients"])
            entry = feed["recipients"].get(canon, _default_recipient_entry(canon))
            if isinstance(r_info, dict):
                if "budget" in r_info:
                    try:
                        entry["budget"] = _parse_budget(r_info.get("budget"))
                    except ValueError:
                        entry["budget"] = r_info.get("budget")
                if r_info.get("notes") is not None:
                    entry["notes"] = str(r_info.get("notes", "")).strip()
            feed["recipients"][canon] = entry
    elif isinstance(raw_recipients, list):
        for r_info in raw_recipients:
            if isinstance(r_info, dict) and r_info.get("name"):
                canon = _canonical_recipient_name(str(r_info["name"]), feed["recipients"])
                entry = feed["recipients"].get(canon, _default_recipient_entry(canon))
                if "budget" in r_info:
                    try:
                        entry["budget"] = _parse_budget(r_info.get("budget"))
                    except ValueError:
                        entry["budget"] = r_info.get("budget")
                if r_info.get("notes") is not None:
                    entry["notes"] = str(r_info.get("notes", "")).strip()
                feed["recipients"][canon] = entry

    seen_ids: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for raw_item in raw_data.get("items") or []:
        if not isinstance(raw_item, dict):
            continue
        try:
            norm = _normalize_item(raw_item, feed["recipients"])
        except ValueError:
            continue
        if norm["id"] in seen_ids:
            items[seen_ids[norm["id"]]] = norm
        else:
            seen_ids[norm["id"]] = len(items)
            items.append(norm)
    feed["items"] = items

    raw_pending = raw_data.get("pending_requests")
    pending_requests: dict[str, dict[str, Any]] = {}
    if isinstance(raw_pending, dict):
        for raw_key, raw_entry in raw_pending.items():
            if not isinstance(raw_entry, dict):
                continue
            key_str = str(raw_key or "").strip()
            if not key_str:
                continue
            if key_str.upper() == "ALL":
                canon_key = "ALL"
            else:
                canon_key = _canonical_recipient_name(key_str, feed["recipients"])
                if canon_key not in feed["recipients"]:
                    continue
            raw_count = raw_entry.get("count", 4)
            if isinstance(raw_count, bool):
                req_count = 4
            elif isinstance(raw_count, int):
                req_count = raw_count
            else:
                try:
                    req_count = int(raw_count)
                except (TypeError, ValueError):
                    req_count = 4
            req_count = max(1, min(12, req_count))
            req_at = str(raw_entry.get("requested_at") or "").strip() or _utc_now_iso()
            req_note = str(raw_entry.get("note") or "").strip()
            raw_oid = raw_entry.get("outbox_id")
            outbox_id = str(raw_oid).strip() if raw_oid is not None and str(raw_oid).strip() else None
            pending_requests[canon_key] = {
                "requested_at": req_at,
                "count": req_count,
                "note": req_note,
                "outbox_id": outbox_id,
            }
    feed["pending_requests"] = pending_requests
    return feed


def _read_feed_unlocked(target: Path) -> dict[str, Any]:
    if not target.exists():
        return _empty_feed()
    raw_text = target.read_text(encoding="utf-8").strip()
    if not raw_text:
        return _empty_feed()
    return _normalize_feed(json.loads(raw_text))


def _write_feed_unlocked(feed: dict[str, Any], target: Path) -> dict[str, Any]:
    normalized = _normalize_feed(feed)
    normalized["updated_at"] = _utc_now_iso()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".gift_feed_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            tmp_f.write(payload)
            tmp_f.flush()
            os.fsync(tmp_f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return copy.deepcopy(normalized)


def load_feed(data_path: str | Path | None = None) -> dict[str, Any]:
    """Load the gift feed JSON state safely under lock."""
    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        return copy.deepcopy(_read_feed_unlocked(target))


def save_feed(feed: dict[str, Any], data_path: str | Path | None = None) -> dict[str, Any]:
    """Atomically validate and persist the gift feed JSON state."""
    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        return _write_feed_unlocked(feed, target)


def add_items(items: list[dict[str, Any]], data_path: str | Path | None = None) -> dict[str, Any]:
    """Add or update curated gift items atomically.

    If an item's id already exists, its metadata (title, price, source, url, image_url, why, round)
    is updated while preserving existing vote and feedback_note unless explicitly supplied.
    """
    if not isinstance(items, list):
        raise TypeError("items must be a list of dicts")
    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        feed = _read_feed_unlocked(target)
        by_id = {item["id"]: idx for idx, item in enumerate(feed["items"])}
        added = 0
        updated = 0
        processed: list[dict[str, Any]] = []
        added_recipients: set[str] = set()
        for raw_item in items:
            raw_id = str(raw_item.get("id", "")).strip() if isinstance(raw_item, dict) else ""
            existing = feed["items"][by_id[raw_id]] if raw_id and raw_id in by_id else None
            norm = _normalize_item(raw_item, feed["recipients"], existing_item=existing)
            norm["updated_at"] = _utc_now_iso()
            if norm["id"] in by_id:
                feed["items"][by_id[norm["id"]]] = norm
                updated += 1
            else:
                by_id[norm["id"]] = len(feed["items"])
                feed["items"].append(norm)
                added += 1
                added_recipients.add(norm["recipient"])
            processed.append(copy.deepcopy(norm))
        if added_recipients:
            pending = feed.get("pending_requests")
            if isinstance(pending, dict):
                for rec_name in added_recipients:
                    pending.pop(rec_name, None)
                pending.pop("ALL", None)
        _write_feed_unlocked(feed, target)
        return {"added": added, "updated": updated, "items": processed}


def record_vote(
    item_id: str,
    vote: str | None = _VOTE_UNSET,
    feedback_note: str | None = None,
    data_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record a vote ('up', 'down', 'purchased', or None) and optional feedback note for an item."""
    clean_id = str(item_id or "").strip()
    if not clean_id:
        raise ValueError("item_id is required")

    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        feed = _read_feed_unlocked(target)
        match: dict[str, Any] | None = None
        for item in feed["items"]:
            if item["id"] == clean_id:
                match = item
                break
        if match is None:
            raise KeyError(f"Gift item not found: {clean_id}")

        if vote != _VOTE_UNSET:
            match["vote"] = _normalize_vote(vote)
        if feedback_note is not None:
            if not isinstance(feedback_note, str):
                raise TypeError("feedback_note must be a string")
            match["feedback_note"] = feedback_note.strip()
        match["updated_at"] = _utc_now_iso()

        _write_feed_unlocked(feed, target)
        return copy.deepcopy(match)


def update_recipient(
    name: str,
    budget: float | str | None = None,
    notes: str | None = None,
    *,
    clear_budget: bool = False,
    data_path: str | Path | None = None,
) -> dict[str, Any]:
    """Update or create a recipient's budget and preference notes."""
    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        feed = _read_feed_unlocked(target)
        canon = _canonical_recipient_name(name, feed["recipients"])
        entry = copy.deepcopy(feed["recipients"].get(canon, _default_recipient_entry(canon)))
        if clear_budget:
            entry["budget"] = None
        elif budget is not None:
            entry["budget"] = _parse_budget(budget)
        if notes is not None:
            if not isinstance(notes, str):
                raise TypeError("notes must be a string")
            entry["notes"] = notes.strip()
        feed["recipients"][canon] = entry
        _write_feed_unlocked(feed, target)
        return copy.deepcopy(entry)


def _parse_iso_utc(raw_ts: str) -> datetime | None:
    cleaned = str(raw_ts or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _next_round_for_target(items: list[dict[str, Any]], target_recipient: str | None) -> int:
    max_round = 0
    for item in items:
        if target_recipient is not None and item.get("recipient") != target_recipient:
            continue
        raw_r = item.get("round")
        if isinstance(raw_r, int) and not isinstance(raw_r, bool):
            max_round = max(max_round, raw_r)
        elif isinstance(raw_r, str) and raw_r.strip().isdigit():
            max_round = max(max_round, int(raw_r.strip()))
    return max_round + 1


def request_more_ideas(
    recipient: str | None = None,
    count: int = 4,
    note: str = "",
    data_path: str | Path | None = None,
    cooldown_seconds: int = 120,
) -> dict[str, Any]:
    """Queue an autonomous Zero synthesis turn in #shopping to source fresh gift ideas."""
    if isinstance(count, bool) or not isinstance(count, int):
        raise TypeError("count must be an integer between 1 and 12")
    if count < 1 or count > 12:
        raise ValueError("count must be between 1 and 12")

    if note is None:
        clean_note = ""
    elif isinstance(note, str):
        clean_note = note.strip()
        if len(clean_note) > 500:
            raise ValueError("note exceeds 500 characters")
    else:
        raise TypeError("note must be a string")

    if recipient is not None and not isinstance(recipient, str):
        raise TypeError("recipient must be a string or None")

    if isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, (int, float)):
        raise TypeError("cooldown_seconds must be a number")
    cooldown_sec = max(0, int(cooldown_seconds))

    target = resolve_data_path(data_path)
    with _FEED_LOCK:
        feed = _read_feed_unlocked(target)

        if recipient is None or not recipient.strip() or recipient.strip().upper() == "ALL":
            target_key = "ALL"
            target_recipient: str | None = None
        else:
            raw_rec = recipient.strip()
            canon = _canonical_recipient_name(raw_rec, feed["recipients"])
            if canon not in feed["recipients"]:
                raise ValueError(f"Unknown recipient: {raw_rec}")
            target_key = canon
            target_recipient = canon

        pending = feed.setdefault("pending_requests", {})
        existing = pending.get(target_key)
        now_dt = datetime.now(UTC).replace(microsecond=0)
        if isinstance(existing, dict) and cooldown_sec > 0:
            req_dt = _parse_iso_utc(str(existing.get("requested_at") or ""))
            if req_dt is not None:
                elapsed = (now_dt - req_dt).total_seconds()
                if elapsed < cooldown_sec:
                    return {
                        "ok": True,
                        "already_pending": True,
                        "request": copy.deepcopy(existing),
                        "outbox_id": existing.get("outbox_id"),
                        "pending_requests": copy.deepcopy(pending),
                    }

        next_round = _next_round_for_target(feed.get("items", []), target_recipient)
        target_label = target_recipient if target_recipient is not None else "all rated recipients"
        summary_cmd = (
            f'python3 /workspace/tools/gift_feed.py summary --recipient "{target_recipient}"'
            if target_recipient is not None
            else "python3 /workspace/tools/gift_feed.py summary"
        )
        note_clause = f"\nRyan's note: {clean_note}" if clean_note else ""
        prompt = (
            f"Ryan clicked 'More Ideas' in https://zero.brock.ventures/gifts for {target_label} "
            f"(requesting {count} new Round {next_round} picks).{note_clause}\n\n"
            f"1. Run `{summary_cmd}` (or `python3 /workspace/tools/gift_feed.py summary`) to inspect current votes, preference notes, and budgets.\n"
            "2. Curate fresh verified gift picks with live prices, product photos (image_url), and direct URLs, "
            "avoiding existing item titles and URLs already in the feed.\n"
            f"3. Set `round: {next_round}` on the new picks and add them via "
            "`python3 /workspace/tools/gift_feed.py add-json <file.json>`.\n"
            "4. Post a concise confirmation summary in #shopping."
        )

        import tools.outbox as outbox_mod

        outbox_res = outbox_mod.queue_outbox_message(
            channel="shopping",
            content=prompt,
            source_turn="gift_feed_ui",
            dedupe_window=cooldown_sec,
            msg_type="agent_turn",
            is_agent_turn=True,
        )
        outbox_id = outbox_res.get("id") if isinstance(outbox_res, dict) else None

        entry = {
            "requested_at": now_dt.isoformat(),
            "count": count,
            "note": clean_note,
            "outbox_id": outbox_id,
        }
        pending[target_key] = entry
        saved = _write_feed_unlocked(feed, target)
        return {
            "ok": True,
            "already_pending": False,
            "request": copy.deepcopy(saved["pending_requests"][target_key]),
            "outbox_id": outbox_id,
            "pending_requests": copy.deepcopy(saved["pending_requests"]),
        }


def _format_price_str(price: Any) -> str:
    if price is None or price == "":
        return "TBD"
    if isinstance(price, (int, float)):
        return f"${int(price)}" if float(price).is_integer() else f"${price:.2f}"
    return str(price)


def summarize_feedback(recipient: str | None = None, data_path: str | Path | None = None) -> dict[str, Any]:
    """Build a structured feedback summary and compact markdown digest for Zero."""
    feed = load_feed(data_path=data_path)
    recipients_map: dict[str, dict[str, Any]] = feed["recipients"]
    items: list[dict[str, Any]] = feed["items"]

    target_recipient: str | None = None
    if recipient is not None and str(recipient).strip():
        req_lower = str(recipient).strip().lower()
        for known in recipients_map:
            if known.lower() == req_lower:
                target_recipient = known
                break
        if target_recipient is None:
            target_recipient = str(recipient).strip()

    counts = {"up": 0, "down": 0, "purchased": 0, "unrated": 0}
    purchased_spend = 0.0
    notes_list: list[dict[str, Any]] = []
    rec_summaries: dict[str, dict[str, Any]] = {}

    ordered_names = list(recipients_map.keys())
    if target_recipient is not None:
        ordered_names = [target_recipient]

    for r_name in ordered_names:
        r_meta = recipients_map.get(r_name, _default_recipient_entry(r_name))
        rec_summaries[r_name] = {
            "name": r_name,
            "budget": r_meta.get("budget"),
            "notes": r_meta.get("notes", ""),
            "counts": {"up": 0, "down": 0, "purchased": 0, "unrated": 0, "total": 0},
            "purchased_spend": 0.0,
            "liked": [],
            "passed": [],
            "purchased": [],
            "unrated": [],
        }

    for item in items:
        r_name = item["recipient"]
        if target_recipient is not None and r_name.lower() != target_recipient.lower():
            continue
        if r_name not in rec_summaries:
            rec_summaries[r_name] = {
                "name": r_name,
                "budget": None,
                "notes": "",
                "counts": {"up": 0, "down": 0, "purchased": 0, "unrated": 0, "total": 0},
                "purchased_spend": 0.0,
                "liked": [],
                "passed": [],
                "purchased": [],
                "unrated": [],
            }
        rec_bucket = rec_summaries[r_name]
        vote = item.get("vote")
        bucket_key = vote if vote in ("up", "down", "purchased") else "unrated"
        counts[bucket_key] += 1
        rec_bucket["counts"][bucket_key] += 1
        rec_bucket["counts"]["total"] += 1

        compact_item = {
            "id": item["id"],
            "title": item["title"],
            "price": item.get("price"),
            "source": item.get("source", ""),
            "round": item.get("round", 1),
            "feedback_note": item.get("feedback_note", ""),
        }
        list_key = {"up": "liked", "down": "passed", "purchased": "purchased", "unrated": "unrated"}[bucket_key]
        rec_bucket[list_key].append(compact_item)

        if bucket_key == "purchased":
            amt = _parse_numeric_amount(item.get("price"))
            if amt is not None:
                purchased_spend += amt
                rec_bucket["purchased_spend"] = round(rec_bucket["purchased_spend"] + amt, 2)

        if item.get("feedback_note"):
            notes_list.append({
                "id": item["id"],
                "recipient": r_name,
                "title": item["title"],
                "vote": vote,
                "feedback_note": item["feedback_note"],
            })

    total_items = sum(counts.values())
    md_lines = [
        f"## Family Gift Feed Feedback ({total_items} items | {counts['up']} liked, {counts['purchased']} purchased, {counts['down']} passed, {counts['unrated']} unrated | ${purchased_spend:.2f} spent)"
    ]
    for r_name, rs in rec_summaries.items():
        if rs["counts"]["total"] == 0 and not rs["notes"] and rs["budget"] is None:
            continue
        budget_part = f" | Budget: {_format_price_str(rs['budget'])}" if rs["budget"] is not None else ""
        spend_part = f" | Spent: ${rs['purchased_spend']:.2f}" if rs["purchased_spend"] > 0 else ""
        md_lines.append(f"\n### {r_name}{budget_part}{spend_part}")
        if rs["notes"]:
            md_lines.append(f"- **Preferences:** {rs['notes']}")
        for label, key in (("Purchased", "purchased"), ("Liked", "liked"), ("Passed", "passed")):
            for entry in rs[key]:
                note_suffix = f" — *Note:* {entry['feedback_note']}" if entry["feedback_note"] else ""
                src_suffix = f" ({entry['source']})" if entry["source"] else ""
                md_lines.append(f"- **{label}:** {entry['title']} [{_format_price_str(entry['price'])}]{src_suffix}{note_suffix}")
        unrated_with_notes = [e for e in rs["unrated"] if e["feedback_note"]]
        for entry in unrated_with_notes:
            md_lines.append(f"- **Unrated w/ note:** {entry['title']} [{_format_price_str(entry['price'])}] — *Note:* {entry['feedback_note']}")
        if rs["counts"]["unrated"] > 0:
            md_lines.append(f"- *Unrated remaining:* {rs['counts']['unrated']}")

    return {
        "updated_at": feed["updated_at"],
        "recipient_filter": target_recipient,
        "total_items": total_items,
        "counts": counts,
        "purchased_spend": round(purchased_spend, 2),
        "recipients": rec_summaries,
        "notes": notes_list,
        "markdown": "\n".join(md_lines),
    }


def render_gift_feed_html(data_path: str | Path | None = None, feed: dict[str, Any] | None = None) -> str:
    """Render the self-contained mobile-first Family Gift Feed HTML/CSS/JS portal."""
    initial_feed = _normalize_feed(feed) if feed is not None else load_feed(data_path=data_path)
    safe_json = (
        json.dumps(initial_feed, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  <title>Family Gift Feed · Private LAN</title>
  <style>
    :root {{
      --bg: #f6f3ec;
      --surface: #ffffff;
      --surface-2: #efeae0;
      --surface-3: #e7dfd1;
      --border: #dfd6c6;
      --text: #1c2420;
      --muted: #646e68;
      --accent: #a67428;
      --accent-soft: rgba(166, 116, 40, 0.12);
      --pine: #216648;
      --pine-soft: rgba(33, 102, 72, 0.13);
      --berry: #b33f48;
      --berry-soft: rgba(179, 63, 72, 0.12);
      --gold: #1f5f8b;
      --gold-soft: rgba(31, 95, 139, 0.13);
      --shadow: 0 6px 20px rgba(28, 36, 32, 0.06);
      --radius: 14px;
      --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, Helvetica, Arial, sans-serif;
    }}
    html[data-theme="dark"] {{
      --bg: #111614;
      --surface: #18201d;
      --surface-2: #202a26;
      --surface-3: #28342f;
      --border: #2c3a34;
      --text: #f2ede3;
      --muted: #98a69f;
      --accent: #d4a359;
      --accent-soft: rgba(212, 163, 89, 0.15);
      --pine: #47a87b;
      --pine-soft: rgba(71, 168, 123, 0.17);
      --berry: #df6b73;
      --berry-soft: rgba(223, 107, 115, 0.17);
      --gold: #6cb4e8;
      --gold-soft: rgba(108, 180, 232, 0.17);
      --shadow: 0 10px 28px rgba(0, 0, 0, 0.28);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: var(--font);
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
    }}
    button, input, textarea {{
      font: inherit;
      color: inherit;
    }}
    .topbar {{
      position: sticky;
      top: 0;
      z-index: 40;
      background: color-mix(in srgb, var(--bg) 88%, transparent);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
    }}
    .topbar-inner {{
      max-width: 1180px;
      margin: 0 auto;
      padding: 12px 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }}
    .brand-icon {{
      width: 38px;
      height: 38px;
      border-radius: 11px;
      background: var(--pine-soft);
      border: 1px solid color-mix(in srgb, var(--pine) 35%, transparent);
      color: var(--pine);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }}
    .brand-title {{
      font-size: 1.05rem;
      font-weight: 700;
      letter-spacing: -0.01em;
      margin: 0;
    }}
    .brand-sub {{
      font-size: 0.78rem;
      color: var(--muted);
      margin: 0;
    }}
    .top-actions {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface);
      padding: 8px 12px;
      min-height: 38px;
      font-size: 0.85rem;
      font-weight: 600;
      cursor: pointer;
      transition: transform 0.12s ease, background 0.15s ease, border-color 0.15s ease;
    }}
    .btn:hover {{
      background: var(--surface-2);
    }}
    .btn:active {{
      transform: scale(0.98);
    }}
    .btn-primary {{
      background: var(--pine);
      color: #ffffff;
      border-color: var(--pine);
    }}
    .btn-primary:hover {{
      background: color-mix(in srgb, var(--pine) 88%, #000000);
    }}
    .btn-accent {{
      background: var(--accent);
      color: #ffffff;
      border-color: var(--accent);
    }}
    .btn-accent:hover {{
      background: color-mix(in srgb, var(--accent) 88%, #000000);
    }}
    .btn.is-pending,
    .btn:disabled {{
      opacity: 0.72;
      cursor: not-allowed;
      background: var(--surface-2);
      color: var(--muted);
      border-color: var(--border);
      transform: none;
    }}
    .btn-icon {{
      width: 38px;
      padding: 0;
    }}
    .container {{
      max-width: 1180px;
      margin: 0 auto;
      padding: 14px 16px 64px;
    }}
    .summary-strip {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px 16px;
      box-shadow: var(--shadow);
      margin-bottom: 14px;
      display: grid;
      gap: 10px;
    }}
    .summary-top {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }}
    .stats-row {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.84rem;
    }}
    .stat-chip {{
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      font-weight: 600;
    }}
    .stat-chip.liked {{ color: var(--pine); background: var(--pine-soft); border-color: transparent; }}
    .stat-chip.purchased {{ color: var(--gold); background: var(--gold-soft); border-color: transparent; }}
    .stat-chip.passed {{ color: var(--berry); background: var(--berry-soft); border-color: transparent; }}
    .budget-meter {{
      display: flex;
      flex-direction: column;
      gap: 5px;
      min-width: 220px;
      flex: 1 1 240px;
      max-width: 420px;
    }}
    .budget-labels {{
      display: flex;
      justify-content: space-between;
      font-size: 0.8rem;
      color: var(--muted);
      font-weight: 600;
    }}
    .progress-track {{
      height: 8px;
      background: var(--surface-2);
      border-radius: 999px;
      overflow: hidden;
    }}
    .progress-fill {{
      height: 100%;
      background: var(--pine);
      border-radius: 999px;
      transition: width 0.25s ease;
    }}
    .progress-fill.over {{
      background: var(--berry);
    }}
    .tabs-scroll {{
      display: flex;
      gap: 8px;
      overflow-x: auto;
      padding: 2px 2px 8px;
      scrollbar-width: none;
      -webkit-overflow-scrolling: touch;
    }}
    .tabs-scroll::-webkit-scrollbar {{ display: none; }}
    .tab-pill {{
      flex: 0 0 auto;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 8px 13px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface);
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      transition: background 0.15s ease, border-color 0.15s ease;
    }}
    .tab-pill:hover {{ background: var(--surface-2); }}
    .tab-pill.active {{
      background: var(--text);
      color: var(--bg);
      border-color: var(--text);
    }}
    .tab-badge {{
      font-size: 0.72rem;
      padding: 1px 7px;
      border-radius: 999px;
      background: var(--surface-2);
      color: var(--muted);
      font-weight: 700;
    }}
    .tab-pill.active .tab-badge {{
      background: color-mix(in srgb, var(--bg) 20%, transparent);
      color: var(--bg);
    }}
    .tab-badge.has-unrated {{
      background: var(--accent-soft);
      color: var(--accent);
    }}
    .tab-pill.active .tab-badge.has-unrated {{
      background: var(--accent);
      color: #ffffff;
    }}
    .filter-bar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      margin: 6px 0 14px;
    }}
    .status-pills {{
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
    }}
    .status-pill {{
      padding: 6px 12px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface);
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
    }}
    .status-pill.active {{
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--accent);
    }}
    .recipient-editor {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 14px 16px;
      margin-bottom: 16px;
      box-shadow: var(--shadow);
    }}
    .recipient-editor-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 10px;
      flex-wrap: wrap;
    }}
    .recipient-editor-title {{
      font-size: 0.92rem;
      font-weight: 700;
      margin: 0;
    }}
    .editor-fields {{
      display: grid;
      grid-template-columns: 140px 1fr auto;
      gap: 10px;
      align-items: end;
    }}
    @media (max-width: 680px) {{
      .editor-fields {{
        grid-template-columns: 1fr;
      }}
    }}
    .field-group {{
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .field-label {{
      font-size: 0.74rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
    }}
    .input {{
      width: 100%;
      padding: 8px 11px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      min-height: 38px;
      font-size: 0.88rem;
      outline: none;
    }}
    .input:focus {{
      border-color: var(--accent);
      background: var(--surface);
    }}
    .cards-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(305px, 1fr));
      gap: 16px;
    }}
    @media (max-width: 640px) {{
      .cards-grid {{
        grid-template-columns: 1fr;
      }}
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      overflow: hidden;
      box-shadow: var(--shadow);
      display: flex;
      flex-direction: column;
      transition: border-color 0.15s ease;
    }}
    .card.vote-up {{ border-color: color-mix(in srgb, var(--pine) 60%, var(--border)); }}
    .card.vote-purchased {{ border-color: color-mix(in srgb, var(--gold) 65%, var(--border)); }}
    .card.vote-down {{ opacity: 0.78; }}
    .card-media {{
      position: relative;
      height: 175px;
      background: var(--surface-2);
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }}
    .card-media img {{
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }}
    .media-fallback {{
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 6px;
      color: var(--muted);
      padding: 16px;
      text-align: center;
      font-size: 0.82rem;
    }}
    .card-badges-top {{
      position: absolute;
      top: 10px;
      left: 10px;
      right: 10px;
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 6px;
      pointer-events: none;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 4px 9px;
      border-radius: 999px;
      font-size: 0.74rem;
      font-weight: 700;
      background: color-mix(in srgb, var(--surface) 92%, transparent);
      border: 1px solid var(--border);
      backdrop-filter: blur(6px);
      color: var(--text);
    }}
    .badge-price {{
      background: var(--text);
      color: var(--bg);
      border-color: transparent;
    }}
    .card-body {{
      padding: 14px 15px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      flex: 1;
    }}
    .card-meta-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.76rem;
      color: var(--muted);
      font-weight: 600;
    }}
    .recipient-tag {{
      color: var(--accent);
      background: var(--accent-soft);
      padding: 2px 8px;
      border-radius: 999px;
      font-weight: 700;
    }}
    .card-title {{
      margin: 0;
      font-size: 1rem;
      font-weight: 700;
      line-height: 1.3;
    }}
    .card-title a {{
      color: inherit;
      text-decoration: none;
    }}
    .card-title a:hover {{
      text-decoration: underline;
      color: var(--pine);
    }}
    .card-why {{
      margin: 0;
      font-size: 0.86rem;
      color: var(--muted);
      background: var(--surface-2);
      border-left: 3px solid var(--accent);
      padding: 8px 10px;
      border-radius: 0 8px 8px 0;
    }}
    .card-link-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 0.82rem;
    }}
    .ext-link {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      color: var(--pine);
      font-weight: 600;
      text-decoration: none;
    }}
    .ext-link:hover {{ text-decoration: underline; }}
    .vote-row {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 7px;
      margin-top: auto;
    }}
    .vote-btn {{
      min-height: 40px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      font-size: 0.82rem;
      font-weight: 700;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 5px;
      transition: all 0.14s ease;
    }}
    .vote-btn:hover {{ background: var(--surface-3); }}
    .vote-btn.active-up {{
      background: var(--pine);
      border-color: var(--pine);
      color: #ffffff;
    }}
    .vote-btn.active-down {{
      background: var(--berry);
      border-color: var(--berry);
      color: #ffffff;
    }}
    .vote-btn.active-purchased {{
      background: var(--gold);
      border-color: var(--gold);
      color: #ffffff;
    }}
    .note-row {{
      display: flex;
      gap: 6px;
      align-items: center;
    }}
    .note-row .input {{
      min-height: 36px;
      font-size: 0.82rem;
      padding: 6px 10px;
    }}
    .note-save-btn {{
      min-height: 36px;
      padding: 0 11px;
      border-radius: 9px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      font-size: 0.8rem;
      font-weight: 600;
      cursor: pointer;
      flex-shrink: 0;
    }}
    .note-save-btn:hover {{ background: var(--surface-3); }}
    .empty-state {{
      background: var(--surface);
      border: 1px dashed var(--border);
      border-radius: var(--radius);
      padding: 36px 20px;
      text-align: center;
      color: var(--muted);
    }}
    .toast {{
      position: fixed;
      bottom: 20px;
      left: 50%;
      transform: translateX(-50%) translateY(20px);
      background: var(--text);
      color: var(--bg);
      padding: 10px 16px;
      border-radius: 999px;
      font-size: 0.85rem;
      font-weight: 600;
      opacity: 0;
      pointer-events: none;
      transition: opacity 0.2s ease, transform 0.2s ease;
      z-index: 60;
      box-shadow: var(--shadow);
    }}
    .toast.show {{
      opacity: 1;
      transform: translateX(-50%) translateY(0);
    }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="brand-icon" aria-hidden="true">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="20 12 20 22 4 22 4 12"></polyline>
            <rect x="2" y="7" width="20" height="5"></rect>
            <line x1="12" y1="22" x2="12" y2="7"></line>
            <path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"></path>
            <path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"></path>
          </svg>
        </div>
        <div>
          <h1 class="brand-title">Family Gift Feed</h1>
          <p class="brand-sub">Private LAN Curation · Thumbs &amp; Notes tune Zero's next round</p>
        </div>
      </div>
      <div class="top-actions">
        <button id="more-ideas-btn" class="btn btn-accent" type="button" title="Ask Zero to curate fresh gift picks in #shopping">
          <span>+ More Ideas</span>
        </button>
        <button id="copy-feedback-btn" class="btn btn-primary" type="button" title="Copy compact markdown summary for Zero">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
            <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
          </svg>
          <span>Copy Feedback for Zero</span>
        </button>
        <button id="refresh-btn" class="btn btn-icon" type="button" title="Refresh from server" aria-label="Refresh">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polyline points="23 4 23 10 17 10"></polyline>
            <polyline points="1 20 1 14 7 14"></polyline>
            <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>
          </svg>
        </button>
        <button id="theme-btn" class="btn btn-icon" type="button" title="Toggle light/dark theme" aria-label="Toggle theme">☾</button>
      </div>
    </div>
  </header>

  <main class="container">
    <section id="summary-strip" class="summary-strip"></section>
    <nav id="recipient-tabs" class="tabs-scroll" aria-label="Recipients"></nav>
    <div class="filter-bar">
      <div id="status-pills" class="status-pills" role="tablist" aria-label="Status filter"></div>
      <div id="recipient-toggle-wrap"></div>
    </div>
    <section id="recipient-editor-slot"></section>
    <section id="cards-slot"></section>
  </main>

  <div id="toast" class="toast" role="status" aria-live="polite"></div>
  <script id="initial-feed-data" type="application/json">{safe_json}</script>
  <script>
    (function () {{
      const STATUS_FILTERS = [
        {{ key: "all", label: "All" }},
        {{ key: "unrated", label: "Needs Rating" }},
        {{ key: "up", label: "Liked" }},
        {{ key: "purchased", label: "Purchased" }},
        {{ key: "down", label: "Passed" }}
      ];

      let feed = JSON.parse(document.getElementById("initial-feed-data").textContent || "{{}}");
      let activeRecipient = "ALL";
      let activeStatus = "all";
      let showAllEditor = false;
      let editorRecipient = "";

      function initTheme() {{
        const saved = localStorage.getItem("giftFeedTheme");
        const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
        const theme = saved || (prefersDark ? "dark" : "light");
        document.documentElement.setAttribute("data-theme", theme);
        document.getElementById("theme-btn").textContent = theme === "dark" ? "☀" : "☾";
      }}

      function toggleTheme() {{
        const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
        const next = cur === "dark" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", next);
        localStorage.setItem("giftFeedTheme", next);
        document.getElementById("theme-btn").textContent = next === "dark" ? "☀" : "☾";
      }}

      let toastTimer = null;
      function showToast(msg) {{
        const el = document.getElementById("toast");
        el.textContent = msg;
        el.classList.add("show");
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => el.classList.remove("show"), 2400);
      }}

      function parsePrice(val) {{
        if (val === null || val === undefined || val === "") return null;
        if (typeof val === "number") return isFinite(val) ? val : null;
        const m = String(val).match(/-?\\d+(?:,\\d{{3}})*(?:\\.\\d+)?/);
        if (!m) return null;
        const n = parseFloat(m[0].replace(/,/g, ""));
        return isFinite(n) ? n : null;
      }}

      function formatPrice(val) {{
        if (val === null || val === undefined || val === "") return "Price TBD";
        if (typeof val === "number") return Number.isInteger(val) ? "$" + val : "$" + val.toFixed(2);
        const s = String(val).trim();
        return s.startsWith("$") ? s : (/^\\d/.test(s) ? "$" + s : s);
      }}

      function safeHttpUrl(raw) {{
        if (!raw) return "";
        const s = String(raw).trim();
        return /^https?:\\/\\//i.test(s) ? s : "";
      }}

      function recipientNames() {{
        return Object.keys(feed.recipients || {{}});
      }}

      function filteredItems(recOverride, statusOverride) {{
        const rec = recOverride !== undefined ? recOverride : activeRecipient;
        const st = statusOverride !== undefined ? statusOverride : activeStatus;
        const items = Array.isArray(feed.items) ? feed.items : [];
        return items.filter(item => {{
          if (rec !== "ALL" && item.recipient !== rec) return false;
          const v = item.vote || "unrated";
          if (st !== "all" && v !== st) return false;
          return true;
        }});
      }}

      function computeStats(rec) {{
        const items = (feed.items || []).filter(i => rec === "ALL" || i.recipient === rec);
        const counts = {{ up: 0, down: 0, purchased: 0, unrated: 0, total: items.length }};
        let spent = 0;
        for (const item of items) {{
          const v = item.vote || "unrated";
          counts[v] = (counts[v] || 0) + 1;
          if (v === "purchased") {{
            const p = parsePrice(item.price);
            if (p !== null) spent += p;
          }}
        }}
        let budget = null;
        if (rec === "ALL") {{
          let sum = 0;
          let hasAny = false;
          for (const r of Object.values(feed.recipients || {{}})) {{
            const b = parsePrice(r.budget);
            if (b !== null) {{ sum += b; hasAny = true; }}
          }}
          if (hasAny) budget = sum;
        }} else if (feed.recipients && feed.recipients[rec]) {{
          budget = parsePrice(feed.recipients[rec].budget);
        }}
        return {{ counts, spent, budget }};
      }}

      function renderSummary() {{
        const slot = document.getElementById("summary-strip");
        const {{ counts, spent, budget }} = computeStats(activeRecipient);
        const scopeLabel = activeRecipient === "ALL" ? "All Family" : activeRecipient;
        const rated = counts.total - counts.unrated;
        const ratePct = counts.total > 0 ? Math.round((rated / counts.total) * 100) : 0;
        const budgetPct = budget && budget > 0 ? Math.min(100, Math.round((spent / budget) * 100)) : 0;
        const overBudget = budget && budget > 0 && spent > budget;

        slot.innerHTML = "";
        const top = document.createElement("div");
        top.className = "summary-top";

        const statsRow = document.createElement("div");
        statsRow.className = "stats-row";
        const chips = [
          [scopeLabel + ": " + rated + "/" + counts.total + " rated (" + ratePct + "%)", ""],
          ["👍 " + counts.up + " Liked", "liked"],
          ["🛍️ " + counts.purchased + " Purchased", "purchased"],
          ["👎 " + counts.down + " Passed", "passed"],
          ["⏳ " + counts.unrated + " Needs Rating", ""]
        ];
        for (const [text, cls] of chips) {{
          const span = document.createElement("span");
          span.className = "stat-chip" + (cls ? " " + cls : "");
          span.textContent = text;
          statsRow.appendChild(span);
        }}

        const meter = document.createElement("div");
        meter.className = "budget-meter";
        const labels = document.createElement("div");
        labels.className = "budget-labels";
        const leftLbl = document.createElement("span");
        leftLbl.textContent = "Purchased Spend: $" + spent.toFixed(0);
        const rightLbl = document.createElement("span");
        rightLbl.textContent = budget !== null ? ("Budget: $" + budget.toFixed(0) + (overBudget ? " (Over)" : "")) : "No budget set";
        labels.appendChild(leftLbl);
        labels.appendChild(rightLbl);

        const track = document.createElement("div");
        track.className = "progress-track";
        const fill = document.createElement("div");
        fill.className = "progress-fill" + (overBudget ? " over" : "");
        fill.style.width = (budget !== null ? budgetPct : ratePct) + "%";
        track.appendChild(fill);

        meter.appendChild(labels);
        meter.appendChild(track);
        top.appendChild(statsRow);
        top.appendChild(meter);
        slot.appendChild(top);
      }}

      function renderTabs() {{
        const nav = document.getElementById("recipient-tabs");
        nav.innerHTML = "";
        const names = ["ALL", ...recipientNames()];
        for (const name of names) {{
          const {{ counts }} = computeStats(name);
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "tab-pill" + (activeRecipient === name ? " active" : "");
          btn.addEventListener("click", () => {{
            activeRecipient = name;
            if (name !== "ALL") editorRecipient = name;
            renderAll();
          }});

          const lbl = document.createElement("span");
          lbl.textContent = name === "ALL" ? "All" : name;
          btn.appendChild(lbl);

          const badge = document.createElement("span");
          const hasUnrated = counts.unrated > 0;
          badge.className = "tab-badge" + (hasUnrated ? " has-unrated" : "");
          if (hasUnrated) {{
            badge.textContent = counts.unrated + " new";
          }} else if (counts.purchased > 0) {{
            badge.textContent = counts.purchased + " bought";
          }} else if (counts.up > 0) {{
            badge.textContent = counts.up + " liked";
          }} else {{
            badge.textContent = String(counts.total);
          }}
          btn.appendChild(badge);
          nav.appendChild(btn);
        }}
      }}

      function renderStatusPills() {{
        const slot = document.getElementById("status-pills");
        slot.innerHTML = "";
        const {{ counts }} = computeStats(activeRecipient);
        for (const f of STATUS_FILTERS) {{
          const cnt = f.key === "all" ? counts.total : (counts[f.key] || 0);
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "status-pill" + (activeStatus === f.key ? " active" : "");
          btn.textContent = f.label + " (" + cnt + ")";
          btn.addEventListener("click", () => {{
            activeStatus = f.key;
            renderAll();
          }});
          slot.appendChild(btn);
        }}

        const toggleWrap = document.getElementById("recipient-toggle-wrap");
        toggleWrap.innerHTML = "";
        if (activeRecipient === "ALL") {{
          const tBtn = document.createElement("button");
          tBtn.type = "button";
          tBtn.className = "btn";
          tBtn.textContent = showAllEditor ? "Hide Budgets & Notes" : "Edit Budgets & Notes";
          tBtn.addEventListener("click", () => {{
            showAllEditor = !showAllEditor;
            if (showAllEditor && !editorRecipient) {{
              editorRecipient = recipientNames()[0] || "";
            }}
            renderRecipientEditor();
            renderStatusPills();
          }});
          toggleWrap.appendChild(tBtn);
        }}
      }}

      async function saveRecipientMeta(name, budgetRaw, notesRaw) {{
        try {{
          const res = await fetch("/api/gifts/recipient", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{
              name,
              budget: budgetRaw === "" ? null : budgetRaw,
              notes: notesRaw
            }})
          }});
          const data = await res.json();
          if (!res.ok || !data.ok) {{
            showToast(data.message || "Failed to save recipient info");
            return;
          }}
          feed.recipients[data.recipient.name] = data.recipient;
          showToast("Saved " + data.recipient.name + "'s budget & notes");
          renderSummary();
          renderRecipientEditor();
        }} catch (err) {{
          showToast("Network error saving recipient");
        }}
      }}

      function renderRecipientEditor() {{
        const slot = document.getElementById("recipient-editor-slot");
        slot.innerHTML = "";
        const target = activeRecipient !== "ALL" ? activeRecipient : (showAllEditor ? (editorRecipient || recipientNames()[0]) : "");
        if (!target || !feed.recipients[target]) return;

        const rec = feed.recipients[target];
        const card = document.createElement("div");
        card.className = "recipient-editor";

        const header = document.createElement("div");
        header.className = "recipient-editor-header";
        const title = document.createElement("h2");
        title.className = "recipient-editor-title";
        title.textContent = target + " · Budget & Gift Hints";
        header.appendChild(title);

        if (activeRecipient === "ALL") {{
          const select = document.createElement("select");
          select.className = "input";
          select.style.width = "auto";
          for (const rn of recipientNames()) {{
            const opt = document.createElement("option");
            opt.value = rn;
            opt.textContent = rn;
            if (rn === target) opt.selected = true;
            select.appendChild(opt);
          }}
          select.addEventListener("change", () => {{
            editorRecipient = select.value;
            renderRecipientEditor();
          }});
          header.appendChild(select);
        }}

        const form = document.createElement("form");
        form.className = "editor-fields";

        const bWrap = document.createElement("div");
        bWrap.className = "field-group";
        const bLbl = document.createElement("label");
        bLbl.className = "field-label";
        bLbl.textContent = "Budget ($)";
        const bInput = document.createElement("input");
        bInput.className = "input";
        bInput.type = "text";
        bInput.inputMode = "decimal";
        bInput.placeholder = "e.g. 75";
        bInput.value = rec.budget !== null && rec.budget !== undefined ? String(rec.budget) : "";
        bWrap.appendChild(bLbl);
        bWrap.appendChild(bInput);

        const nWrap = document.createElement("div");
        nWrap.className = "field-group";
        const nLbl = document.createElement("label");
        nLbl.className = "field-label";
        nLbl.textContent = "Preferences / Tuning Notes for Zero";
        const nInput = document.createElement("input");
        nInput.className = "input";
        nInput.type = "text";
        nInput.placeholder = "e.g. loves gardening, cozy tea gear, no scented candles";
        nInput.value = rec.notes || "";
        nWrap.appendChild(nLbl);
        nWrap.appendChild(nInput);

        const saveBtn = document.createElement("button");
        saveBtn.type = "submit";
        saveBtn.className = "btn btn-primary";
        saveBtn.textContent = "Save Hints";

        form.addEventListener("submit", (e) => {{
          e.preventDefault();
          saveRecipientMeta(target, bInput.value.trim(), nInput.value.trim());
        }});

        form.appendChild(bWrap);
        form.appendChild(nWrap);
        form.appendChild(saveBtn);
        card.appendChild(header);
        card.appendChild(form);
        slot.appendChild(card);
      }}

      async function sendVote(itemId, nextVote, noteVal) {{
        try {{
          const payload = {{ item_id: itemId }};
          if (nextVote !== undefined) payload.vote = nextVote;
          if (noteVal !== undefined) payload.feedback_note = noteVal;
          const res = await fetch("/api/gifts/vote", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify(payload)
          }});
          const data = await res.json();
          if (!res.ok || !data.ok) {{
            showToast(data.message || "Failed to save feedback");
            return;
          }}
          const idx = (feed.items || []).findIndex(i => i.id === itemId);
          if (idx >= 0) feed.items[idx] = data.item;
          showToast(
            nextVote === undefined
              ? "Note saved"
              : (data.item.vote ? "Marked " + data.item.vote : "Cleared rating")
          );
          renderAll();
        }} catch (err) {{
          showToast("Network error saving vote");
        }}
      }}

      function buildFallbackMedia(sourceText) {{
        const wrap = document.createElement("div");
        wrap.className = "media-fallback";
        wrap.innerHTML = '<svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 12 20 22 4 22 4 12"></polyline><rect x="2" y="7" width="20" height="5"></rect><line x1="12" y1="22" x2="12" y2="7"></line><path d="M12 7H7.5a2.5 2.5 0 0 1 0-5C11 2 12 7 12 7z"></path><path d="M12 7h4.5a2.5 2.5 0 0 0 0-5C13 2 12 7 12 7z"></path></svg>';
        const lbl = document.createElement("span");
        lbl.textContent = sourceText || "Curated Gift Idea";
        wrap.appendChild(lbl);
        return wrap;
      }}

      function renderCards() {{
        const slot = document.getElementById("cards-slot");
        slot.innerHTML = "";
        const items = filteredItems();
        if (!items.length) {{
          const empty = document.createElement("div");
          empty.className = "empty-state";
          const hasAny = (feed.items || []).length > 0;
          const h3 = document.createElement("h3");
          h3.style.margin = "0 0 6px";
          h3.textContent = hasAny ? "No gifts match this filter" : "No curated gifts in the feed yet";
          const p = document.createElement("p");
          p.style.margin = "0";
          p.textContent = hasAny
            ? "Try switching recipient tabs or status filters above."
            : "Ask Zero to curate Round 1 gift ideas for the family.";
          empty.appendChild(h3);
          empty.appendChild(p);
          const recStats = computeStats(activeRecipient);
          if (recStats.counts.unrated === 0) {{
            const reqWrap = document.createElement("div");
            reqWrap.style.marginTop = "14px";
            const reqBtn = document.createElement("button");
            reqBtn.type = "button";
            const pending = getPendingRequest(activeRecipient);
            reqBtn.className = "btn" + (pending ? " is-pending" : "");
            reqBtn.disabled = Boolean(pending);
            reqBtn.textContent = pending
              ? "Requested · Zero is sourcing..."
              : (activeRecipient === "ALL"
                ? "+ Request More Ideas"
                : ("+ Request More Ideas for " + activeRecipient));
            reqBtn.addEventListener("click", requestMoreIdeas);
            reqWrap.appendChild(reqBtn);
            empty.appendChild(reqWrap);
          }}
          slot.appendChild(empty);
          return;
        }}

        const orderWeight = {{ undefined: 0, null: 0, "": 0, up: 1, purchased: 2, down: 3 }};
        const sorted = [...items].sort((a, b) => (orderWeight[a.vote] ?? 0) - (orderWeight[b.vote] ?? 0));

        const grid = document.createElement("div");
        grid.className = "cards-grid";

        for (const item of sorted) {{
          const card = document.createElement("article");
          card.className = "card" + (item.vote ? " vote-" + item.vote : "");

          // Media header
          const media = document.createElement("div");
          media.className = "card-media";
          const imgUrl = safeHttpUrl(item.image_url);
          if (imgUrl) {{
            const img = document.createElement("img");
            img.src = imgUrl;
            img.alt = item.title;
            img.loading = "lazy";
            img.addEventListener("error", () => {{
              img.remove();
              media.appendChild(buildFallbackMedia(item.source));
            }});
            media.appendChild(img);
          }} else {{
            media.appendChild(buildFallbackMedia(item.source));
          }}

          const badgesTop = document.createElement("div");
          badgesTop.className = "card-badges-top";
          const srcBadge = document.createElement("span");
          srcBadge.className = "badge";
          srcBadge.textContent = item.source || "Curated Pick";
          const priceBadge = document.createElement("span");
          priceBadge.className = "badge badge-price";
          priceBadge.textContent = formatPrice(item.price);
          badgesTop.appendChild(srcBadge);
          badgesTop.appendChild(priceBadge);
          media.appendChild(badgesTop);
          card.appendChild(media);

          // Card Body
          const body = document.createElement("div");
          body.className = "card-body";

          const metaRow = document.createElement("div");
          metaRow.className = "card-meta-row";
          const recTag = document.createElement("span");
          recTag.className = "recipient-tag";
          recTag.textContent = item.recipient;
          const rndTag = document.createElement("span");
          rndTag.textContent = "Round " + (item.round || 1);
          metaRow.appendChild(recTag);
          metaRow.appendChild(rndTag);
          body.appendChild(metaRow);

          const titleEl = document.createElement("h3");
          titleEl.className = "card-title";
          const extUrl = safeHttpUrl(item.url);
          if (extUrl) {{
            const a = document.createElement("a");
            a.href = extUrl;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.textContent = item.title;
            titleEl.appendChild(a);
          }} else {{
            titleEl.textContent = item.title;
          }}
          body.appendChild(titleEl);

          if (item.why) {{
            const whyEl = document.createElement("p");
            whyEl.className = "card-why";
            whyEl.textContent = item.why;
            body.appendChild(whyEl);
          }}

          if (extUrl) {{
            const linkRow = document.createElement("div");
            linkRow.className = "card-link-row";
            const link = document.createElement("a");
            link.className = "ext-link";
            link.href = extUrl;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = "Open product page ↗";
            linkRow.appendChild(link);
            body.appendChild(linkRow);
          }}

          // Vote buttons
          const voteRow = document.createElement("div");
          voteRow.className = "vote-row";
          const voteDefs = [
            ["up", "👍 Like", "active-up"],
            ["down", "👎 Pass", "active-down"],
            ["purchased", "🛍️ Bought", "active-purchased"]
          ];
          for (const [val, label, activeCls] of voteDefs) {{
            const vBtn = document.createElement("button");
            vBtn.type = "button";
            vBtn.className = "vote-btn" + (item.vote === val ? " " + activeCls : "");
            vBtn.textContent = label;
            vBtn.addEventListener("click", () => {{
              const nextVote = item.vote === val ? null : val;
              sendVote(item.id, nextVote, noteInput.value);
            }});
            voteRow.appendChild(vBtn);
          }}
          body.appendChild(voteRow);

          // Inline feedback note
          const noteRow = document.createElement("form");
          noteRow.className = "note-row";
          const noteInput = document.createElement("input");
          noteInput.className = "input";
          noteInput.type = "text";
          noteInput.placeholder = "Add note for Zero (price, style, already owns...)";
          noteInput.value = item.feedback_note || "";
          const noteBtn = document.createElement("button");
          noteBtn.type = "submit";
          noteBtn.className = "note-save-btn";
          noteBtn.textContent = "Save";
          noteRow.addEventListener("submit", (e) => {{
            e.preventDefault();
            sendVote(item.id, undefined, noteInput.value);
          }});
          noteRow.appendChild(noteInput);
          noteRow.appendChild(noteBtn);
          body.appendChild(noteRow);

          card.appendChild(body);
          grid.appendChild(card);
        }}

        slot.appendChild(grid);
      }}

      function buildFeedbackMarkdown() {{
        const lines = ["## Gift Feed Feedback"];
        const targetNames = activeRecipient === "ALL" ? recipientNames() : [activeRecipient];
        for (const rName of targetNames) {{
          const rec = (feed.recipients || {{}})[rName] || {{}};
          const rItems = (feed.items || []).filter(i => i.recipient === rName && (i.vote || i.feedback_note));
          if (!rItems.length && !rec.notes && (rec.budget === null || rec.budget === undefined)) continue;
          const bStr = rec.budget !== null && rec.budget !== undefined ? " (Budget: " + formatPrice(rec.budget) + ")" : "";
          lines.push("\\n### " + rName + bStr);
          if (rec.notes) lines.push("- Preferences: " + rec.notes);
          for (const item of rItems) {{
            const tag = item.vote ? item.vote.toUpperCase() : "NOTE";
            const noteStr = item.feedback_note ? " — " + item.feedback_note : "";
            lines.push("- [" + tag + "] " + item.title + " (" + formatPrice(item.price) + ")" + noteStr);
          }}
        }}
        return lines.join("\\n");
      }}

      async function copyFeedback() {{
        const md = buildFeedbackMarkdown();
        try {{
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            await navigator.clipboard.writeText(md);
          }} else {{
            const ta = document.createElement("textarea");
            ta.value = md;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            ta.remove();
          }}
          showToast("Copied markdown feedback for Zero");
        }} catch (err) {{
          showToast("Copy failed — check clipboard permissions");
        }}
      }}

      function getPendingRequest(rec) {{
        const pending = feed.pending_requests || {{}};
        if (rec === "ALL") return pending.ALL || null;
        return pending[rec] || pending.ALL || null;
      }}

      function renderMoreIdeasButton() {{
        const btn = document.getElementById("more-ideas-btn");
        if (!btn) return;
        const pending = getPendingRequest(activeRecipient);
        if (pending) {{
          btn.disabled = true;
          btn.classList.add("is-pending");
          btn.classList.remove("btn-accent");
          btn.textContent = "Requested · Zero is sourcing...";
        }} else {{
          btn.disabled = false;
          btn.classList.remove("is-pending");
          btn.classList.add("btn-accent");
          btn.textContent = activeRecipient === "ALL"
            ? "+ More Ideas"
            : ("+ More Ideas for " + activeRecipient);
        }}
      }}

      async function requestMoreIdeas() {{
        const btn = document.getElementById("more-ideas-btn");
        if (btn) btn.disabled = true;
        try {{
          const res = await fetch("/api/gifts/request-more", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{
              recipient: activeRecipient === "ALL" ? null : activeRecipient,
              count: 4
            }})
          }});
          const data = await res.json();
          if (!res.ok || !data.ok) {{
            showToast(data.message || "Failed to request more ideas");
            renderMoreIdeasButton();
            return;
          }}
          if (data.pending_requests) {{
            feed.pending_requests = data.pending_requests;
          }}
          renderAll();
          if (data.already_pending) {{
            showToast("Zero is already sourcing new picks in #shopping");
          }} else {{
            showToast("Zero notified in #shopping — new picks coming soon");
          }}
        }} catch (err) {{
          showToast("Network error requesting more ideas");
          renderMoreIdeasButton();
        }}
      }}

      async function refreshFeed() {{
        try {{
          const res = await fetch("/api/gifts");
          if (!res.ok) throw new Error("HTTP " + res.status);
          feed = await res.json();
          renderAll();
          showToast("Feed refreshed");
        }} catch (err) {{
          showToast("Could not refresh feed");
        }}
      }}

      function renderAll() {{
        renderMoreIdeasButton();
        renderSummary();
        renderTabs();
        renderStatusPills();
        renderRecipientEditor();
        renderCards();
      }}

      document.getElementById("theme-btn").addEventListener("click", toggleTheme);
      document.getElementById("more-ideas-btn").addEventListener("click", requestMoreIdeas);
      document.getElementById("copy-feedback-btn").addEventListener("click", copyFeedback);
      document.getElementById("refresh-btn").addEventListener("click", refreshFeed);

      initTheme();
      renderAll();
    }})();
  </script>
</body>
</html>"""


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the private LAN Family Christmas Gift Feed.")
    parser.add_argument("--data-path", default=None, help="Override path to gift_feed.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sum = sub.add_parser("summary", help="Summarize Ryan's votes and notes for Zero")
    p_sum.add_argument("--recipient", default=None, help="Filter summary to one recipient")
    p_sum.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON instead of markdown")

    p_add = sub.add_parser("add-json", help="Add curated gift items from a JSON file")
    p_add.add_argument("file", help="Path to JSON file containing a list of items or {'items': [...]}")

    p_list = sub.add_parser("list", help="List gift items in the feed")
    p_list.add_argument("--recipient", default=None, help="Filter by recipient name")
    p_list.add_argument("--vote", default=None, choices=["up", "down", "purchased", "unrated"], help="Filter by vote state")
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    args = parser.parse_args(argv)
    dp = args.data_path

    if args.command == "summary":
        summary = summarize_feedback(recipient=args.recipient, data_path=dp)
        if args.as_json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        else:
            print(summary["markdown"])
        return 0

    if args.command == "add-json":
        src = Path(args.file)
        raw = json.loads(src.read_text(encoding="utf-8"))
        items = raw["items"] if isinstance(raw, dict) and "items" in raw else raw
        result = add_items(items, data_path=dp)
        print(json.dumps({"ok": True, "added": result["added"], "updated": result["updated"]}, indent=2))
        return 0

    if args.command == "list":
        feed = load_feed(data_path=dp)
        items = feed["items"]
        if args.recipient:
            r_low = args.recipient.strip().lower()
            items = [i for i in items if i["recipient"].lower() == r_low]
        if args.vote:
            if args.vote == "unrated":
                items = [i for i in items if i.get("vote") is None]
            else:
                items = [i for i in items if i.get("vote") == args.vote]
        if args.as_json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            if not items:
                print("No gift items match filter.")
            for i in items:
                vote_lbl = i.get("vote") or "unrated"
                note_lbl = f" | note={i['feedback_note']}" if i.get("feedback_note") else ""
                print(f"[{i['id']}] {i['recipient']} | {i['title']} ({_format_price_str(i.get('price'))}) | vote={vote_lbl}{note_lbl}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
