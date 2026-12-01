"""Shared price-tracking primitives for Zero domain monitor sidecars.

Provides:
- Granular retail/vehicle stock state enum (`StockState`) and normalization helpers.
- Idempotent SQLite price history storage (`PriceHistoryStore`) with true
  all-time-low (ATL) calculation and prior-state lookup for relist detection.
- Bot-block / CAPTCHA detection (`detect_captcha_or_block`).
- Self-healing HTML extraction wrapper (`extract_listings_with_llm_fallback`)
  that falls back to `tools.llm_sidecar.call_sidecar_llm_json` only when a
  deterministic parser returns no results on a non-blocked page.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

log = logging.getLogger("price_tracker_core")


class StockState(str, Enum):
    """Canonical availability states across retail and listing monitors."""

    IN_STOCK = "in_stock"
    BACKORDER = "backorder"
    OUT_OF_STOCK = "out_of_stock"
    PRE_ORDER = "pre_order"
    RELISTED = "relisted"
    DISCONTINUED = "discontinued"
    UNKNOWN = "unknown"

    def __str__(self) -> str:
        return self.value


ORDERABLE_STATES: frozenset[StockState] = frozenset(
    {
        StockState.IN_STOCK,
        StockState.BACKORDER,
        StockState.PRE_ORDER,
        StockState.RELISTED,
    }
)

_SCHEMA_ORG_MAP: dict[str, StockState] = {
    "instock": StockState.IN_STOCK,
    "limitedavailability": StockState.IN_STOCK,
    "onlineonly": StockState.IN_STOCK,
    "instoreonly": StockState.IN_STOCK,
    "outofstock": StockState.OUT_OF_STOCK,
    "soldout": StockState.OUT_OF_STOCK,
    "backorder": StockState.BACKORDER,
    "preorder": StockState.PRE_ORDER,
    "discontinued": StockState.DISCONTINUED,
}

_BLOCK_MARKERS: tuple[str, ...] = (
    "cf-turnstile",
    "captcha",
    "access denied",
    "robot check",
    "perimeterx",
    "datadome",
    "px-captcha",
    "g-recaptcha",
    "hcaptcha",
    "verify you are human",
    "are you a human",
    "attention required! | cloudflare",
    "just a moment...",
)

_SKIP_HTML_TAGS = frozenset({"script", "style", "noscript"})
_VALID_HTML_TAG_RE = re.compile(r"^[a-z][a-z0-9:-]*$")
_STANDARD_HTML_TAGS = frozenset(
    {
        "a", "abbr", "acronym", "address", "area", "article", "aside", "audio",
        "b", "base", "basefont", "bdi", "bdo", "big", "blockquote", "body", "br", "button",
        "canvas", "caption", "center", "cite", "code", "col", "colgroup",
        "data", "datalist", "dd", "del", "details", "dfn", "dialog", "dir", "div", "dl", "dt",
        "em", "embed",
        "fieldset", "figcaption", "figure", "font", "footer", "form", "frame", "frameset",
        "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html",
        "i", "iframe", "img", "input", "ins",
        "kbd",
        "label", "legend", "li", "link",
        "main", "map", "mark", "marquee", "math", "menu", "meta", "meter",
        "nav", "nobr", "noframes", "noscript",
        "object", "ol", "optgroup", "option", "output",
        "p", "param", "picture", "pre", "progress",
        "q",
        "rp", "rt", "ruby",
        "s", "samp", "script", "search", "section", "select", "small", "source", "span",
        "strike", "strong", "style", "sub", "summary", "sup", "svg",
        "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "time",
        "title", "tr", "track", "tt",
        "u", "ul",
        "var", "video",
        "wbr",
    }
)
_WS_RE = re.compile(r"\s+")


def normalize_stock_state(
    raw: StockState | str | None = None,
    available: bool | None = None,
) -> StockState:
    """Normalize schema.org URLs, retail phrases, and boolean availability flags."""
    if isinstance(raw, StockState):
        if raw != StockState.UNKNOWN:
            return raw
    elif raw is not None:
        text = str(raw).strip()
        if text:
            lowered = text.lower()
            # Extract trailing segment for schema.org or URI values
            tail = lowered.rsplit("/", 1)[-1] if "/" in lowered else lowered
            compact = re.sub(r"[\s_-]+", "", tail)
            if compact in _SCHEMA_ORG_MAP:
                return _SCHEMA_ORG_MAP[compact]

            # Check multi-word / keyword phrases in specificity order
            if any(
                tok in lowered
                for tok in ("discontinued", "no longer available", "end of life", "eol")
            ):
                return StockState.DISCONTINUED
            if any(tok in lowered for tok in ("relisted", "re-listed")):
                return StockState.RELISTED
            if any(
                tok in lowered
                for tok in ("pre-order", "preorder", "pre order", "presale", "pre-sell")
            ):
                return StockState.PRE_ORDER
            if any(
                tok in lowered
                for tok in ("backorder", "back-order", "back order", "backordered")
            ):
                return StockState.BACKORDER
            if any(
                tok in lowered
                for tok in (
                    "out of stock",
                    "out-of-stock",
                    "out_of_stock",
                    "sold out",
                    "sold-out",
                    "sold_out",
                    "currently unavailable",
                    "not available",
                    "unavailable",
                    "stockout",
                )
            ):
                return StockState.OUT_OF_STOCK
            if any(
                tok in lowered
                for tok in (
                    "in stock",
                    "in-stock",
                    "in_stock",
                    "limited availability",
                    "limited_availability",
                    "ready to ship",
                    "available now",
                    "add to cart",
                    "buy now",
                    "available",
                )
            ):
                return StockState.IN_STOCK

    if available is True:
        return StockState.IN_STOCK
    if available is False:
        return StockState.OUT_OF_STOCK
    return StockState.UNKNOWN


def is_orderable(state: StockState | str) -> bool:
    """Return True if the normalized stock state allows placing an order."""
    normalized = state if isinstance(state, StockState) else normalize_stock_state(state)
    return normalized in ORDERABLE_STATES


def is_true_all_time_low(
    current_price: float | None,
    prior_low_price: float | None,
    tolerance: float = 0.01,
) -> bool:
    """Return True only when a prior low exists and current_price beats it by > tolerance."""
    if current_price is None or prior_low_price is None:
        return False
    if isinstance(current_price, bool) or isinstance(prior_low_price, bool):
        return False
    try:
        curr = float(current_price)
        prior = float(prior_low_price)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(curr) and math.isfinite(prior)):
        return False
    return curr < (prior - tolerance)


def detect_captcha_or_block(html_text: str) -> bool:
    """Detect common anti-bot, CAPTCHA, or access-denied HTML interstitials."""
    if not html_text:
        return False
    lowered = html_text.lower()
    return any(marker in lowered for marker in _BLOCK_MARKERS)


def _coerce_positive_price(raw_price: Any) -> float | None:
    """Parse a positive finite numeric price, returning None if invalid."""
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, str):
        cleaned = raw_price.replace("$", "").replace(",", "").strip()
        if not cleaned:
            return None
        try:
            val = float(cleaned)
        except ValueError:
            return None
    else:
        try:
            val = float(raw_price)
        except (TypeError, ValueError):
            return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


class _HtmlTextExtractor(HTMLParser):
    """Extract plain text from HTML while preserving non-tag tokens like Vector<T>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    @staticmethod
    def _is_html_tag(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        if not _VALID_HTML_TAG_RE.match(tag):
            return False
        if tag in _STANDARD_HTML_TAGS or ":" in tag or "-" in tag:
            return True
        return any(val is not None for _, val in attrs)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if self._is_html_tag(tag_lower, attrs):
            self._parts.append(" ")
            return
        raw = self.get_starttag_text()
        self._parts.append(raw if raw is not None else f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_depth > 0:
            return
        tag_lower = tag.lower()
        if tag_lower in _SKIP_HTML_TAGS:
            return
        if self._is_html_tag(tag_lower, attrs):
            self._parts.append(" ")
            return
        raw = self.get_starttag_text()
        self._parts.append(raw if raw is not None else f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if _VALID_HTML_TAG_RE.match(tag_lower):
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def handle_comment(self, data: str) -> None:
        return

    def get_text(self) -> str:
        return "".join(self._parts)


def _strip_html_for_llm(html_text: str, max_html_chars: int) -> str:
    """Strip scripts/styles/tags and collapse whitespace to fit max_html_chars."""
    if max_html_chars <= 0 or not html_text:
        return ""
    extractor = _HtmlTextExtractor()
    extractor.feed(html_text)
    extractor.close()
    collapsed = _WS_RE.sub(" ", extractor.get_text()).strip()
    return collapsed[:max_html_chars]


def _default_llm_caller(prompt: str) -> dict[str, Any] | list[Any] | None:
    """Lazy wrapper around tools.llm_sidecar.call_sidecar_llm_json."""
    try:
        from tools.llm_sidecar import call_sidecar_llm_json
    except ImportError:
        from llm_sidecar import call_sidecar_llm_json
    return call_sidecar_llm_json(job_key="price_tracker_heal", prompt=prompt)


def extract_listings_with_llm_fallback(
    html_text: str,
    source: str,
    url: str,
    domain_hint: str,
    deterministic_parser: Callable[[str], list[dict[str, Any]]],
    llm_caller: Callable[[str], dict[str, Any] | list[Any] | None] | None = None,
    max_html_chars: int = 8000,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run deterministic_parser first; heal via LLM only on empty non-blocked HTML."""
    meta: dict[str, Any] = {
        "healed": False,
        "blocked": False,
        "suggested_selector": None,
    }
    if not html_text or not isinstance(html_text, str) or not html_text.strip():
        return [], meta

    try:
        parsed = deterministic_parser(html_text)
        if parsed:
            return list(parsed), meta
    except Exception as exc:  # noqa: BLE001
        log.warning("Deterministic parser failed for %s (%s): %s", source, url, exc)

    if detect_captcha_or_block(html_text):
        meta["blocked"] = True
        return [], meta

    snippet = _strip_html_for_llm(html_text, max_html_chars=max_html_chars)
    if not snippet:
        return [], meta

    prompt = (
        f"You are extracting structured product/listing prices for domain '{domain_hint}'.\n"
        f"Source: {source}\n"
        f"URL: {url}\n\n"
        "Return ONLY valid JSON matching:\n"
        '{"items": [{"title": "<string>", "price": <number>, "url": "<string>", '
        '"stock_state": "<in_stock|backorder|out_of_stock|pre_order|relisted|discontinued>"}], '
        '"suggested_selector": "<css selector or null>"}\n\n'
        f"Page text snippet:\n{snippet}"
    )

    caller = llm_caller or _default_llm_caller
    try:
        response = caller(prompt)
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM fallback failed for %s (%s): %s", source, url, exc)
        return [], meta

    if not isinstance(response, dict):
        return [], meta

    raw_selector = response.get("suggested_selector")
    suggested_selector = (
        raw_selector.strip() if isinstance(raw_selector, str) and raw_selector.strip() else None
    )
    meta["suggested_selector"] = suggested_selector

    raw_items = response.get("items")
    if not isinstance(raw_items, list):
        return [], meta

    healed_items: list[dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        title = str(raw_item.get("title") or "").strip()
        price = _coerce_positive_price(raw_item.get("price"))
        if not title or price is None:
            continue

        item_url = str(raw_item.get("url") or url).strip() or url
        state = normalize_stock_state(
            raw_item.get("stock_state"),
            available=raw_item.get("available") if isinstance(raw_item.get("available"), bool) else None,
        )
        if state == StockState.UNKNOWN:
            state = StockState.IN_STOCK

        healed_items.append(
            {
                "title": title,
                "price": price,
                "url": item_url,
                "stock_state": state.value,
                "source": source,
            }
        )

    meta["healed"] = bool(healed_items)
    return healed_items, meta


class PriceHistoryStore:
    """SQLite-backed price & stock-state history store shared across trackers."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._is_memory = str(db_path) == ":memory:"
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tracker_price_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tracker_name TEXT NOT NULL,
                        item_key TEXT NOT NULL,
                        observed_date TEXT NOT NULL,
                        observed_ts TEXT,
                        price REAL NOT NULL,
                        stock_state TEXT NOT NULL,
                        source TEXT,
                        title TEXT,
                        url TEXT,
                        meta_json TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tph_tracker_date
                    ON tracker_price_history (tracker_name, observed_date)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_tph_tracker_item
                    ON tracker_price_history (tracker_name, item_key, observed_date)
                    """
                )
        finally:
            conn.close()

    def record_observations(
        self,
        tracker_name: str,
        items: Sequence[dict[str, Any]],
        observed_date: str,
        observed_ts: str | None = None,
    ) -> int:
        """Idempotently record daily observations for tracker_name on observed_date."""
        self._ensure_schema()
        if not items:
            return 0

        date_str = str(observed_date)
        ts_str = (
            str(observed_ts)
            if observed_ts is not None
            else datetime.now(UTC).isoformat(timespec="seconds")
        )

        rows: list[tuple[Any, ...]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_key = item.get("item_key") or item.get("vin") or item.get("id")
            if raw_key is None or not str(raw_key).strip():
                continue
            item_key = str(raw_key).strip()

            price = _coerce_positive_price(item.get("price"))
            if price is None:
                continue

            raw_state = item.get("stock_state")
            available = item.get("available") if isinstance(item.get("available"), bool) else None
            if raw_state is None and available is None:
                state = StockState.IN_STOCK
            else:
                state = normalize_stock_state(raw_state, available=available)
                if state == StockState.UNKNOWN and raw_state is None:
                    state = StockState.IN_STOCK

            raw_meta_json = item.get("meta_json")
            raw_meta = item.get("meta")
            if isinstance(raw_meta_json, str):
                meta_json: str | None = raw_meta_json
            elif raw_meta_json is not None:
                meta_json = json.dumps(raw_meta_json, sort_keys=True)
            elif isinstance(raw_meta, str):
                meta_json = raw_meta
            elif raw_meta is not None:
                meta_json = json.dumps(raw_meta, sort_keys=True)
            else:
                meta_json = None

            source = str(item["source"]) if item.get("source") is not None else None
            title = str(item["title"]) if item.get("title") is not None else None
            url = str(item["url"]) if item.get("url") is not None else None

            rows.append(
                (
                    tracker_name,
                    item_key,
                    date_str,
                    ts_str,
                    price,
                    state.value,
                    source,
                    title,
                    url,
                    meta_json,
                )
            )

        if not rows:
            return 0

        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    DELETE FROM tracker_price_history
                    WHERE tracker_name = ? AND observed_date = ?
                    """,
                    (tracker_name, date_str),
                )
                conn.executemany(
                    """
                    INSERT INTO tracker_price_history (
                        tracker_name, item_key, observed_date, observed_ts,
                        price, stock_state, source, title, url, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        finally:
            conn.close()
        return len(rows)

    def get_all_time_lows(
        self,
        tracker_name: str,
        exclude_date: str | None = None,
        orderable_only: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Return lowest historical observation per item_key for tracker_name."""
        self._ensure_schema()
        clauses = ["tracker_name = ?"]
        params: list[Any] = [tracker_name]

        if exclude_date is not None:
            clauses.append("observed_date != ?")
            params.append(str(exclude_date))

        if orderable_only:
            orderable_values = sorted(s.value for s in ORDERABLE_STATES)
            placeholders = ", ".join("?" for _ in orderable_values)
            clauses.append(f"stock_state IN ({placeholders})")
            params.extend(orderable_values)

        where = " AND ".join(clauses)
        sql = f"""
            SELECT id, tracker_name, item_key, observed_date, observed_ts,
                   price, stock_state, source, title, url, meta_json
            FROM tracker_price_history
            WHERE {where}
            ORDER BY price ASC, observed_date ASC, id ASC
        """

        conn = self._connect()
        try:
            lows: dict[str, dict[str, Any]] = {}
            for row in conn.execute(sql, params):
                key = row["item_key"]
                if key not in lows:
                    lows[key] = dict(row)
            return lows
        finally:
            conn.close()

    def get_last_states(
        self,
        tracker_name: str,
        before_date: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return the most recent observation per item_key for tracker_name."""
        self._ensure_schema()
        clauses = ["tracker_name = ?"]
        params: list[Any] = [tracker_name]

        if before_date is not None:
            clauses.append("observed_date < ?")
            params.append(str(before_date))

        where = " AND ".join(clauses)
        sql = f"""
            SELECT id, tracker_name, item_key, observed_date, observed_ts,
                   price, stock_state, source, title, url, meta_json
            FROM tracker_price_history
            WHERE {where}
            ORDER BY observed_date DESC, observed_ts DESC, id DESC
        """

        conn = self._connect()
        try:
            states: dict[str, dict[str, Any]] = {}
            for row in conn.execute(sql, params):
                key = row["item_key"]
                if key not in states:
                    states[key] = dict(row)
            return states
        finally:
            conn.close()
