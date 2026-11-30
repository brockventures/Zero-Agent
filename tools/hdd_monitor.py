"""Weekly Sunday Enterprise CMR HDD Market Monitor for Zero (#homelab).

Tracks 16TB-24TB CMR enterprise/NAS hard drives (Seagate IronWolf Pro,
Seagate Exos, WD Red Pro) across Amazon (via tools/amazon_serpapi.py) and
secondary retailers (ServerPartDeals, B&H Photo, Newegg) with per-source
exception isolation, SQLite historical price tracking, $/TB calculation,
and mobile-safe Discord digest formatting.

Host 2 (DS1525+) context:
- SHR array with 2x 16TB Seagate IronWolf Pro CMR drives and 3 open bays.
- Sweet spot: 16TB-20TB CMR enterprise drives in pairs.
- Thresholds: Good <= $18/TB, Target Buy <= $15/TB.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")

import requests
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter

log = logging.getLogger("hdd_monitor")

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(TOOLS_DIR.parent) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR.parent))

try:
    from tools.price_tracker_core import (
        ORDERABLE_STATES,
        StockState,
        extract_listings_with_llm_fallback,
        is_orderable,
        normalize_stock_state,
    )
except ImportError:
    from price_tracker_core import (
        ORDERABLE_STATES,
        StockState,
        extract_listings_with_llm_fallback,
        is_orderable,
        normalize_stock_state,
    )

PT = ZoneInfo("America/Los_Angeles")
ORDERABLE_STOCK_VALUES: tuple[str, ...] = tuple(sorted(s.value for s in ORDERABLE_STATES))
_STOCK_BADGE_MAP: dict[str, str] = {
    StockState.BACKORDER.value: " [Backorder]",
    StockState.PRE_ORDER.value: " [Pre-Order]",
    StockState.RELISTED.value: " [Relisted]",
}

DB_PATH = Path(os.environ.get("HDD_PRICES_DB", "/workspace/data/hdd_prices.db"))
DEFAULT_CHART_PATH = Path(
    os.environ.get("HDD_PRICE_CHART_PATH", "/workspace/data/hdd_price_chart.png")
)
HOMELAB_CHANNEL_ID = 1544955535722545253

TARGET_CAPACITIES = (16,)
SWEET_SPOT_CAPACITIES = (16,)
TARGET_FAMILIES = ("IronWolf Pro", "Exos", "WD Red Pro")

GOOD_PRICE_PER_TB = 18.0
TARGET_BUY_PER_TB = 15.0

MIN_VALID_PRICE = 120.0
MAX_VALID_PRICE = 1500.0
MAX_DIGEST_CHARS = 1900

REQUEST_TIMEOUT = 15
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

AMAZON_QUERIES = (
    "Seagate IronWolf Pro 16TB",
    "Seagate Exos 16TB",
    "WD Red Pro 16TB",
)

_CAPACITY_RE = re.compile(r"\b(16)\s*TB\b", re.IGNORECASE)
_MODEL_RE = re.compile(r"\b(ST\d{4,5}[A-Z0-9]{2,6}|WD\d{3,4}[A-Z0-9]{3,6})\b", re.IGNORECASE)
_PRICE_RE = re.compile(r"\$?\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)")
_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_EXCLUDE_KEYWORDS = (
    "enclosure",
    "caddy",
    "docking",
    "usb dock",
    "adapter",
    "cable",
    "2-pack",
    "2 pack",
    "4-pack",
    "4 pack",
    "multi-pack",
    "multipack",
    "bundle",
    "lot of",
    "nvme",
    "ssd",
    "diskstation",
    "heatsink",
)

_RECERT_KEYWORDS = (
    "recertified",
    "refurbished",
    "renewed",
    "reconditioned",
    "pre-owned",
    "used",
)


# --------------------------------------------------------------------------
# Parsing & classification helpers
# --------------------------------------------------------------------------


def parse_price(raw: Any) -> float | None:
    """Parse a raw price string or number into a float."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else None
    text = str(raw).strip()
    m = _PRICE_RE.search(text)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        return round(val, 2) if val > 0 else None
    except ValueError:
        return None


def parse_capacity_tb(title: str) -> int | None:
    """Extract target drive capacity in TB (16, 18, 20, 22, 24) from title."""
    if not title:
        return None
    m = _CAPACITY_RE.search(title)
    if not m:
        return None
    cap = int(m.group(1))
    return cap if cap in TARGET_CAPACITIES else None


def classify_family(title: str) -> str | None:
    """Classify a listing title into one of the target CMR enterprise families."""
    t = (title or "").lower()
    if not t:
        return None
    if "ironwolf pro" in t:
        return "IronWolf Pro"
    if "exos" in t:
        return "Exos"
    if "wd red pro" in t or ("red pro" in t and ("wd" in t or "western digital" in t)):
        return "WD Red Pro"
    return None


def extract_model_number(title: str) -> str:
    """Extract a Seagate or WD model number if present in the title."""
    if not title:
        return ""
    m = _MODEL_RE.search(title)
    return m.group(1).upper() if m else ""


def detect_condition(title: str) -> str:
    """Detect whether a drive listing is New or Recertified/Refurbished."""
    t = (title or "").lower()
    if any(kw in t for kw in _RECERT_KEYWORDS):
        return "Recertified"
    return "New"


def is_excluded_title(title: str) -> bool:
    """Return True if the title looks like an accessory, enclosure, SSD, or multi-pack."""
    t = (title or "").lower()
    return any(kw in t for kw in _EXCLUDE_KEYWORDS)


def compute_price_per_tb(price: float, capacity_tb: int) -> float:
    """Compute $/TB rounded to 2 decimal places."""
    if price is None or price <= 0:
        raise ValueError(f"Invalid price: {price}")
    if capacity_tb is None or capacity_tb <= 0:
        raise ValueError(f"Invalid capacity_tb: {capacity_tb}")
    return round(float(price) / int(capacity_tb), 2)


def classify_deal_tier(price_per_tb: float) -> str:
    """Classify $/TB into 'target_buy' (<= $15), 'good' (<= $18), or 'watch'."""
    if price_per_tb <= TARGET_BUY_PER_TB:
        return "target_buy"
    if price_per_tb <= GOOD_PRICE_PER_TB:
        return "good"
    return "watch"


def _resolve_stock_state(
    raw_state: Any = None,
    available: bool | None = None,
) -> StockState:
    """Normalize raw stock_state/available values, defaulting omitted state to in_stock."""
    avail_flag = available if isinstance(available, bool) else None
    state = normalize_stock_state(raw_state, available=avail_flag)
    if state == StockState.UNKNOWN and (
        (raw_state is None or str(raw_state).strip() == "") and avail_flag is None
    ):
        return StockState.IN_STOCK
    return state


def _is_item_orderable(item: dict[str, Any]) -> bool:
    """Return True when a listing has an orderable stock_state (defaults to in_stock)."""
    raw_state = item.get("stock_state")
    if raw_state is None or str(raw_state).strip() == "":
        return True
    return is_orderable(raw_state)


def normalize_listing(raw: dict[str, Any], source: str) -> dict[str, Any] | None:
    """Normalize a raw retailer record into a canonical HDD listing dict."""
    title = str(raw.get("title") or "").strip()
    if not title or is_excluded_title(title):
        return None

    family = classify_family(title)
    if family not in TARGET_FAMILIES:
        return None

    capacity_tb = parse_capacity_tb(title)
    if capacity_tb not in TARGET_CAPACITIES:
        return None

    price = parse_price(raw.get("price"))
    if price is None or price < MIN_VALID_PRICE or price > MAX_VALID_PRICE:
        return None

    price_per_tb = compute_price_per_tb(price, capacity_tb)
    model = str(raw.get("model") or extract_model_number(title)).strip().upper()
    condition = str(raw.get("condition") or detect_condition(title)).strip()
    url = str(raw.get("url") or raw.get("link") or "").strip()
    tier = classify_deal_tier(price_per_tb)
    stock_state = _resolve_stock_state(raw.get("stock_state"), raw.get("available")).value

    uid_seed = f"{source}|{family}|{capacity_tb}|{condition}|{model or title.lower()}|{url}"
    uid = hashlib.md5(uid_seed.encode("utf-8")).hexdigest()[:12]

    return {
        "id": uid,
        "source": source,
        "family": family,
        "capacity_tb": capacity_tb,
        "model": model,
        "condition": condition,
        "title": title,
        "price": price,
        "price_per_tb": price_per_tb,
        "tier": tier,
        "url": url,
        "stock_state": stock_state,
    }


# --------------------------------------------------------------------------
# Retailer fetchers (per-source isolated)
# --------------------------------------------------------------------------


def _get_search_amazon() -> Callable[..., str]:
    """Import search_amazon lazily so tests and standalone runs both resolve cleanly."""
    try:
        from tools.amazon_serpapi import search_amazon
    except ImportError:
        from amazon_serpapi import search_amazon
    return search_amazon


def _clean_amazon_url(asin: str | None, raw_link: str | None) -> str:
    """Prefer short canonical /dp/ASIN URLs to keep Discord messages compact."""
    asin_clean = (asin or "").strip().upper()
    if asin_clean:
        return f"https://www.amazon.com/dp/{asin_clean}"
    link = (raw_link or "").strip()
    if link and not link.startswith("http"):
        return f"https://www.amazon.com{link if link.startswith('/') else '/' + link}"
    return link


def fetch_amazon_listings() -> list[dict[str, Any]]:
    """Query Amazon via tools/amazon_serpapi.py (search_amazon) for target CMR drives."""
    search_fn = _get_search_amazon()
    listings: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    errors: list[str] = []
    succeeded = 0

    for query in AMAZON_QUERIES:
        raw_json = search_fn(query=query, amazon_domain="amazon.com", limit=10)
        payload = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
        if not isinstance(payload, dict) or not payload.get("ok"):
            err = payload.get("error", "Unknown SerpApi error") if isinstance(payload, dict) else "Invalid response"
            errors.append(str(err))
            continue

        succeeded += 1
        for item in payload.get("products", []) or []:
            if not isinstance(item, dict):
                continue
            url = _clean_amazon_url(item.get("asin"), item.get("link"))
            norm = normalize_listing(
                {
                    "title": item.get("title"),
                    "price": item.get("price"),
                    "url": url,
                },
                source="Amazon",
            )
            if norm and (not norm["url"] or norm["url"] not in seen_urls):
                if norm["url"]:
                    seen_urls.add(norm["url"])
                listings.append(norm)

    if succeeded == 0 and errors:
        raise RuntimeError(f"Amazon SerpApi failed for all queries: {errors[0]}")
    return listings


def fetch_serverpartdeals_listings() -> list[dict[str, Any]]:
    """Query ServerPartDeals Shopify catalog JSON for 16TB-24TB CMR drives."""
    url = "https://serverpartdeals.com/products.json?limit=250"
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()

    listings: list[dict[str, Any]] = []
    for prod in data.get("products", []) or []:
        if not isinstance(prod, dict):
            continue
        title = str(prod.get("title") or "").strip()
        handle = str(prod.get("handle") or "").strip()
        prod_url = f"https://serverpartdeals.com/products/{handle}" if handle else ""
        variants = prod.get("variants") or []
        available_prices = [
            parse_price(v.get("price"))
            for v in variants
            if isinstance(v, dict) and v.get("available", True)
        ]
        valid_avail_prices = [p for p in available_prices if p is not None]
        if valid_avail_prices:
            best_price = min(valid_avail_prices)
            stock_state = StockState.IN_STOCK.value
        else:
            all_prices = [
                parse_price(v.get("price"))
                for v in variants
                if isinstance(v, dict)
            ]
            valid_all_prices = [p for p in all_prices if p is not None]
            if not valid_all_prices:
                continue
            best_price = min(valid_all_prices)
            stock_state = StockState.OUT_OF_STOCK.value
        norm = normalize_listing(
            {
                "title": title,
                "price": best_price,
                "url": prod_url,
                "stock_state": stock_state,
            },
            source="ServerPartDeals",
        )
        if norm:
            listings.append(norm)
    return listings


def _extract_json_ld_products(html_text: str, base_url: str, source: str) -> list[dict[str, Any]]:
    """Parse schema.org Product JSON-LD blocks from retailer search HTML."""
    listings: list[dict[str, Any]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        ntype = node.get("@type")
        if ntype == "ItemList":
            for el in node.get("itemListElement", []) or []:
                if isinstance(el, dict):
                    _walk(el.get("item") or el)
            return
        if ntype == "Product" or (isinstance(ntype, list) and "Product" in ntype):
            title = node.get("name") or ""
            offers = node.get("offers")
            offer_list = (
                offers
                if isinstance(offers, list)
                else ([offers] if isinstance(offers, dict) else [])
            )
            parsed_offers: list[tuple[float, StockState, str]] = []
            for offer in offer_list:
                if not isinstance(offer, dict):
                    continue
                raw_price = offer.get("price")
                if raw_price is None:
                    raw_price = offer.get("lowPrice")
                price = parse_price(raw_price)
                if price is None:
                    continue
                raw_avail = (
                    offer.get("availability")
                    if offer.get("availability") is not None
                    else node.get("availability")
                )
                state = _resolve_stock_state(raw_avail)
                offer_url = str(offer.get("url") or "").strip()
                parsed_offers.append((price, state, offer_url))

            if parsed_offers:
                orderable_offers = [o for o in parsed_offers if is_orderable(o[1])]
                pool = orderable_offers if orderable_offers else parsed_offers
                chosen_price, chosen_state, chosen_offer_url = min(pool, key=lambda o: o[0])
                fallback_url = offer_list[0].get("url") if offer_list and isinstance(offer_list[0], dict) else ""
                link = str(node.get("url") or chosen_offer_url or fallback_url or "").strip()
                if link and link.startswith("/"):
                    link = f"{base_url.rstrip('/')}{link}"
                norm = normalize_listing(
                    {
                        "title": title,
                        "price": chosen_price,
                        "url": link,
                        "stock_state": chosen_state.value,
                    },
                    source=source,
                )
                if norm:
                    listings.append(norm)
            return
        if "@graph" in node:
            _walk(node["@graph"])

    for block in _JSON_LD_RE.findall(html_text or ""):
        try:
            parsed = json.loads(block.strip())
            _walk(parsed)
        except Exception as exc:  # noqa: BLE001
            log.debug("Skipping malformed JSON-LD block from %s: %s", source, exc)
            continue
    return listings


def _fetch_html_with_healing(
    url: str,
    base_url: str,
    source: str,
    llm_caller: Callable[[str], dict[str, Any] | list[Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Fetch search HTML, parse JSON-LD, and self-heal via LLM when non-blocked HTML yields 0 items."""
    resp = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()

    extracted, meta = extract_listings_with_llm_fallback(
        html_text=resp.text,
        source=source,
        url=url,
        domain_hint="enterprise 16TB CMR hard drives (Seagate IronWolf Pro, Seagate Exos, WD Red Pro)",
        deterministic_parser=lambda html: _extract_json_ld_products(html, base_url, source),
        llm_caller=llm_caller,
    )
    if meta.get("blocked"):
        log.warning("Bot block or CAPTCHA detected from %s (%s)", source, url)
        return []
    if meta.get("suggested_selector"):
        log.info(
            "Self-heal suggested CSS selector for %s: %s",
            source,
            meta["suggested_selector"],
        )
    if not meta.get("healed"):
        return extracted

    healed_listings: list[dict[str, Any]] = []
    for item in extracted:
        item_url = str(item.get("url") or "").strip()
        if item_url.startswith("/"):
            item_url = f"{base_url.rstrip('/')}{item_url}"
        norm = normalize_listing(
            {
                "title": item.get("title"),
                "price": item.get("price"),
                "url": item_url,
                "stock_state": item.get("stock_state"),
            },
            source=source,
        )
        if norm:
            norm["_healed"] = True
            healed_listings.append(norm)
    return healed_listings


def fetch_bh_listings(
    llm_caller: Callable[[str], dict[str, Any] | list[Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Query B&H Photo search for 16TB-24TB IronWolf Pro / Exos / WD Red Pro."""
    url = "https://www.bhphotovideo.com/c/search?Ntt=Seagate+IronWolf+Pro+Exos+WD+Red+Pro+Hard+Drive"
    return _fetch_html_with_healing(
        url=url,
        base_url="https://www.bhphotovideo.com",
        source="B&H",
        llm_caller=llm_caller,
    )


def fetch_newegg_listings(
    llm_caller: Callable[[str], dict[str, Any] | list[Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Query Newegg search for 16TB IronWolf Pro / Exos / WD Red Pro."""
    url = "https://www.newegg.com/p/pl?d=Seagate+IronWolf+Pro+Exos+WD+Red+Pro+16TB"
    return _fetch_html_with_healing(
        url=url,
        base_url="https://www.newegg.com",
        source="Newegg",
        llm_caller=llm_caller,
    )


DEFAULT_SOURCES: tuple[tuple[str, Callable[[], list[dict[str, Any]]]], ...] = (
    ("Amazon", fetch_amazon_listings),
    ("ServerPartDeals", fetch_serverpartdeals_listings),
    ("B&H", fetch_bh_listings),
    ("Newegg", fetch_newegg_listings),
)


def collect_all_listings(
    sources: tuple[tuple[str, Callable[[], list[dict[str, Any]]]], ...] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Collect normalized HDD listings across all sources with per-source exception isolation."""
    active_sources = sources if sources is not None else DEFAULT_SOURCES
    all_listings: list[dict[str, Any]] = []
    source_status: dict[str, dict[str, Any]] = {}

    for name, fetcher in active_sources:
        try:
            items = fetcher() or []
            healed = any(bool(item.get("_healed")) for item in items if isinstance(item, dict))
            deduped: dict[str, dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                lid = item.get("id") or f"{name}|{item.get('title')}|{item.get('price')}"
                existing = deduped.get(lid)
                if existing is None or item.get("price", float("inf")) < existing.get("price", float("inf")):
                    deduped[lid] = item
            clean_items = list(deduped.values())
            oos_count = sum(1 for item in clean_items if not _is_item_orderable(item))
            all_listings.extend(clean_items)
            source_status[name] = {
                "ok": True,
                "count": len(clean_items),
                "oos_count": oos_count,
                "healed": healed,
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            log.warning("HDD source %s failed gracefully: %s", name, err_msg)
            source_status[name] = {
                "ok": False,
                "count": 0,
                "oos_count": 0,
                "healed": False,
                "error": err_msg,
            }

    all_listings.sort(key=lambda x: (x["price_per_tb"], x["price"], x["capacity_tb"]))
    return all_listings, source_status


# --------------------------------------------------------------------------
# SQLite price history persistence
# --------------------------------------------------------------------------


def init_db(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    """Open and initialize the SQLite price history database."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS price_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observed_date TEXT NOT NULL,
            observed_ts INTEGER NOT NULL,
            source TEXT NOT NULL,
            family TEXT NOT NULL,
            capacity_tb INTEGER NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            condition TEXT NOT NULL DEFAULT 'New',
            title TEXT NOT NULL,
            price REAL NOT NULL,
            price_per_tb REAL NOT NULL,
            url TEXT NOT NULL DEFAULT '',
            stock_state TEXT NOT NULL DEFAULT 'in_stock'
        )
        """
    )
    existing_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(price_observations)")
    }
    if "stock_state" not in existing_cols:
        conn.execute(
            "ALTER TABLE price_observations ADD COLUMN stock_state TEXT NOT NULL DEFAULT 'in_stock'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_obs_date ON price_observations(observed_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_obs_family_cap ON price_observations(family, capacity_tb)"
    )
    conn.commit()
    return conn


def record_observations(
    listings: list[dict[str, Any]],
    observed_date: str,
    db_path: Path | str = DB_PATH,
    observed_ts: int | None = None,
) -> int:
    """Persist observations for observed_date idempotently (replaces same-date rows)."""
    if not listings:
        init_db(db_path).close()
        return 0

    ts = int(observed_ts if observed_ts is not None else datetime.now(PT).timestamp())
    conn = init_db(db_path)
    try:
        with conn:
            conn.execute(
                "DELETE FROM price_observations WHERE observed_date = ?",
                (observed_date,),
            )
            rows = [
                (
                    observed_date,
                    ts,
                    item["source"],
                    item["family"],
                    int(item["capacity_tb"]),
                    item.get("model", ""),
                    item.get("condition", "New"),
                    item["title"],
                    float(item["price"]),
                    float(item["price_per_tb"]),
                    item.get("url", ""),
                    _resolve_stock_state(item.get("stock_state"), item.get("available")).value,
                )
                for item in listings
            ]
            conn.executemany(
                """
                INSERT INTO price_observations (
                    observed_date, observed_ts, source, family, capacity_tb,
                    model, condition, title, price, price_per_tb, url, stock_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)
    finally:
        conn.close()


def get_historical_lows(
    db_path: Path | str = DB_PATH,
    exclude_date: str | None = None,
    condition: str | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    """Return lowest observed orderable price & $/TB per (family, capacity_tb)."""
    path = Path(db_path)
    if not path.exists():
        return {}
    conn = init_db(path)
    try:
        placeholders = ", ".join("?" for _ in ORDERABLE_STOCK_VALUES)
        clauses: list[str] = [f"stock_state IN ({placeholders})"]
        params: list[Any] = list(ORDERABLE_STOCK_VALUES)
        if exclude_date:
            clauses.append("observed_date != ?")
            params.append(exclude_date)
        if condition:
            clauses.append("condition = ?")
            params.append(condition)

        where = f"WHERE {' AND '.join(clauses)}"
        sql = f"""
            SELECT family, capacity_tb, price, price_per_tb, source, observed_date, model, condition, stock_state
            FROM price_observations
            {where}
            ORDER BY price ASC, observed_date DESC
        """
        lows: dict[tuple[str, int], dict[str, Any]] = {}
        for row in conn.execute(sql, params):
            key = (row["family"], int(row["capacity_tb"]))
            if key not in lows:
                lows[key] = {
                    "min_price": float(row["price"]),
                    "min_price_per_tb": float(row["price_per_tb"]),
                    "source": row["source"],
                    "observed_date": row["observed_date"],
                    "model": row["model"],
                    "condition": row["condition"],
                    "stock_state": row["stock_state"],
                }
        return lows
    finally:
        conn.close()


def get_previous_best_prices(
    db_path: Path | str = DB_PATH,
    before_date: str | None = None,
) -> dict[tuple[str, int], float]:
    """Return the most recent prior observation's minimum orderable price per (family, capacity_tb)."""
    path = Path(db_path)
    if not path.exists():
        return {}
    conn = init_db(path)
    try:
        placeholders = ", ".join("?" for _ in ORDERABLE_STOCK_VALUES)
        if before_date:
            row = conn.execute(
                f"SELECT MAX(observed_date) AS prev_date FROM price_observations WHERE observed_date < ? AND stock_state IN ({placeholders})",
                (before_date, *ORDERABLE_STOCK_VALUES),
            ).fetchone()
        else:
            row = conn.execute(
                f"SELECT MAX(observed_date) AS prev_date FROM price_observations WHERE stock_state IN ({placeholders})",
                ORDERABLE_STOCK_VALUES,
            ).fetchone()
        prev_date = row["prev_date"] if row else None
        if not prev_date:
            return {}

        out: dict[tuple[str, int], float] = {}
        for r in conn.execute(
            f"""
            SELECT family, capacity_tb, MIN(price) AS min_price
            FROM price_observations
            WHERE observed_date = ? AND stock_state IN ({placeholders})
            GROUP BY family, capacity_tb
            """,
            (prev_date, *ORDERABLE_STOCK_VALUES),
        ):
            out[(r["family"], int(r["capacity_tb"]))] = float(r["min_price"])
        return out
    finally:
        conn.close()


def get_price_history(
    family: str | None = None,
    capacity_tb: int | None = None,
    limit: int = 30,
    db_path: Path | str = DB_PATH,
) -> list[dict[str, Any]]:
    """Query daily minimum orderable price history from SQLite."""
    path = Path(db_path)
    if not path.exists():
        return []
    conn = init_db(path)
    try:
        placeholders = ", ".join("?" for _ in ORDERABLE_STOCK_VALUES)
        clauses: list[str] = [f"stock_state IN ({placeholders})"]
        params: list[Any] = list(ORDERABLE_STOCK_VALUES)
        if family:
            clauses.append("family = ?")
            params.append(family)
        if capacity_tb is not None:
            clauses.append("capacity_tb = ?")
            params.append(int(capacity_tb))

        where = f"WHERE {' AND '.join(clauses)}"
        sql = f"""
            SELECT observed_date, family, capacity_tb,
                   MIN(price) AS min_price,
                   MIN(price_per_tb) AS min_price_per_tb,
                   COUNT(*) AS listing_count
            FROM price_observations
            {where}
            GROUP BY observed_date, family, capacity_tb
            ORDER BY observed_date DESC, capacity_tb ASC, family ASC
            LIMIT ?
        """
        params.append(max(1, int(limit)))
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Matplotlib price chart rendering (New vs Recertified $/TB)
# --------------------------------------------------------------------------


def render_hdd_price_chart(
    db_path: Path | str = DB_PATH,
    output_path: Path | str = DEFAULT_CHART_PATH,
) -> Path | None:
    """Render a dark-mode matplotlib $/TB chart of New vs Recertified enterprise HDD prices."""
    path = Path(db_path)
    if not path.exists():
        return None

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='price_observations' LIMIT 1"
        ).fetchone()
        if not tbl:
            return None

        cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(price_observations)")
        }
        if "stock_state" in cols:
            placeholders = ", ".join("?" for _ in ORDERABLE_STOCK_VALUES)
            rows = conn.execute(
                f"""
                SELECT observed_date, condition, MIN(price_per_tb) AS min_price_per_tb, MIN(price) AS min_price
                FROM price_observations
                WHERE condition IN ('New', 'Recertified')
                  AND stock_state IN ({placeholders})
                GROUP BY observed_date, condition
                ORDER BY observed_date ASC, condition ASC
                LIMIT 500
                """,
                ORDERABLE_STOCK_VALUES,
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT observed_date, condition, MIN(price_per_tb) AS min_price_per_tb, MIN(price) AS min_price
                FROM price_observations
                WHERE condition IN ('New', 'Recertified')
                GROUP BY observed_date, condition
                ORDER BY observed_date ASC, condition ASC
                LIMIT 500
                """
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return None

    # Discord dark-mode aesthetic palette
    bg_color = "#1e1f22"
    card_color = "#2b2d31"
    border_color = "#3f4147"
    grid_color = "#35373c"
    text_primary = "#f2f3f5"
    text_muted = "#949ba4"

    color_new = "#58a6ff"       # Electric Blue / Cyan
    color_recert = "#d29922"    # Bright Amber / Gold
    ref_target = "#3fb950"      # Emerald Green ($15/TB)
    ref_good = "#a371f7"        # Amethyst Purple ($18/TB)

    all_dates = sorted({r["observed_date"] for r in rows})
    new_points = [
        (r["observed_date"], float(r["min_price_per_tb"]), float(r["min_price"]))
        for r in rows
        if r["condition"] == "New"
    ]
    recert_points = [
        (r["observed_date"], float(r["min_price_per_tb"]), float(r["min_price"]))
        for r in rows
        if r["condition"] == "Recertified"
    ]

    all_ptb = [float(r["min_price_per_tb"]) for r in rows]
    y_min_val = min(all_ptb + [TARGET_BUY_PER_TB, GOOD_PRICE_PER_TB])
    y_max_val = max(all_ptb + [TARGET_BUY_PER_TB, GOOD_PRICE_PER_TB])
    y_span = max(y_max_val - y_min_val, 5.0)

    fig = Figure(figsize=(10, 5.5), dpi=150)
    fig.patch.set_facecolor(bg_color)
    ax = fig.add_subplot(111)
    ax.set_facecolor(card_color)

    for spine in ax.spines.values():
        spine.set_color(border_color)
        spine.set_linewidth(1.1)

    ax.grid(True, linestyle=":", alpha=0.6, color=grid_color)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda x, pos: f"${x:.0f}"))

    # Reference lines (Target Buy $15/TB, Good Value $18/TB)
    ax.axhline(
        GOOD_PRICE_PER_TB,
        color=ref_good,
        linestyle="--",
        linewidth=1.2,
        alpha=0.85,
        label=f"Good Value (${GOOD_PRICE_PER_TB:.0f}/TB)",
        zorder=2,
    )
    ax.axhline(
        TARGET_BUY_PER_TB,
        color=ref_target,
        linestyle="--",
        linewidth=1.2,
        alpha=0.85,
        label=f"Target Buy (${TARGET_BUY_PER_TB:.0f}/TB)",
        zorder=2,
    )

    if len(all_dates) == 1:
        # Single-date comparison bars for Day 1
        d = all_dates[0]
        ax.set_ylim(0, max(y_max_val + y_span * 0.35, 22.0))
        bars_data = []
        if new_points:
            bars_data.append(("New", new_points[0][1], new_points[0][2], color_new))
        if recert_points:
            bars_data.append(("Recertified", recert_points[0][1], recert_points[0][2], color_recert))

        x_coords = list(range(len(bars_data)))
        for x, (cat, ptb, price, col) in zip(x_coords, bars_data):
            ax.bar(
                x,
                ptb,
                width=0.45,
                color=col,
                alpha=0.85,
                edgecolor=col,
                linewidth=1.5,
                label=f"{cat} (Cheapest: ${ptb:.2f}/TB • ${price:.2f})",
                zorder=3,
            )
            ax.text(
                x,
                ptb + 0.5,
                f"${ptb:.2f}/TB\n(${price:.2f})",
                ha="center",
                va="bottom",
                fontsize=11,
                fontweight="bold",
                color=text_primary,
                zorder=4,
            )

        ax.set_xticks(x_coords)
        ax.set_xticklabels([f"{cat}\n({d})" for cat, _, _, _ in bars_data], fontsize=10.5, color=text_primary)
        ax.set_xlim(-0.6, len(bars_data) - 0.4)
    else:
        # Multi-date dual time series with markers and latest value callouts
        y_low = max(0.0, y_min_val - y_span * 0.25)
        y_high = y_max_val + y_span * 0.4
        ax.set_ylim(y_low, y_high)

        date_to_x = {d: i for i, d in enumerate(all_dates)}

        if new_points:
            x_vals = [date_to_x[p[0]] for p in new_points]
            y_vals = [p[1] for p in new_points]
            last_pt = new_points[-1]
            ax.plot(
                x_vals,
                y_vals,
                color=color_new,
                marker="o",
                markersize=7,
                linewidth=2.2,
                label=f"New (Latest: ${last_pt[1]:.2f}/TB • ${last_pt[2]:.2f})",
                zorder=3,
            )
            ax.annotate(
                f"${last_pt[1]:.2f}/TB\n(${last_pt[2]:.2f})",
                xy=(x_vals[-1], y_vals[-1]),
                xytext=(0, 10),
                textcoords="offset points",
                ha="center",
                fontsize=9.5,
                fontweight="bold",
                color=color_new,
                bbox={"boxstyle": "round,pad=0.3", "fc": card_color, "ec": color_new, "alpha": 0.9},
                zorder=5,
            )

        if recert_points:
            x_vals = [date_to_x[p[0]] for p in recert_points]
            y_vals = [p[1] for p in recert_points]
            last_pt = recert_points[-1]
            ax.plot(
                x_vals,
                y_vals,
                color=color_recert,
                marker="s",
                markersize=7,
                linewidth=2.2,
                label=f"Recertified (Latest: ${last_pt[1]:.2f}/TB • ${last_pt[2]:.2f})",
                zorder=3,
            )
            ax.annotate(
                f"${last_pt[1]:.2f}/TB\n(${last_pt[2]:.2f})",
                xy=(x_vals[-1], y_vals[-1]),
                xytext=(0, 10),
                textcoords="offset points",
                ha="center",
                fontsize=9.5,
                fontweight="bold",
                color=color_recert,
                bbox={"boxstyle": "round,pad=0.3", "fc": card_color, "ec": color_recert, "alpha": 0.9},
                zorder=5,
            )

        ax.set_xticks(range(len(all_dates)))
        rot = 25 if len(all_dates) > 5 else 0
        align = "right" if len(all_dates) > 5 else "center"
        ax.set_xticklabels(all_dates, rotation=rot, ha=align, fontsize=9.5, color=text_muted)
        ax.set_xlim(-0.5, len(all_dates) - 0.5)

    ax.set_title(
        "16TB Enterprise CMR HDD Prices ($/TB) — New vs Recertified",
        fontsize=13.5,
        fontweight="bold",
        color=text_primary,
        pad=16,
    )
    ax.set_ylabel("Price ($ / TB)", fontsize=11, fontweight="bold", color=text_muted, labelpad=8)
    ax.tick_params(axis="y", colors=text_muted, labelsize=9.5)
    ax.tick_params(axis="x", colors=text_muted)

    leg = ax.legend(
        loc="upper right",
        framealpha=0.9,
        facecolor=card_color,
        edgecolor=border_color,
        fontsize=9.5,
        labelcolor=text_primary,
    )
    if leg:
        for text in leg.get_texts():
            text.set_color(text_primary)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=fig.get_facecolor(), bbox_inches="tight")
    return out_path


# --------------------------------------------------------------------------
# Digest formatting (Discord-mobile safe, <= 1900 chars, no pipe tables)
# --------------------------------------------------------------------------


def _format_deal_line(
    item: dict[str, Any],
    historical_lows: dict[tuple[str, int], dict[str, Any]],
    prev_best: dict[tuple[str, int], float],
) -> str:
    """Format a single drive deal into a compact mobile-safe bullet line."""
    key = (item["family"], item["capacity_tb"])
    price = item["price"]
    pptb = item["price_per_tb"]
    tier = item.get("tier") or classify_deal_tier(pptb)

    badge = "🔥" if tier == "target_buy" else ("✅" if tier == "good" else "•")
    cond_tag = " (Recert)" if item.get("condition") == "Recertified" else ""
    stock_state = _resolve_stock_state(item.get("stock_state"), item.get("available")).value
    stock_tag = _STOCK_BADGE_MAP.get(stock_state, "")

    hist = historical_lows.get(key)
    atl_tag = ""
    if hist is None or price < hist["min_price"]:
        atl_tag = " · 🆕 ATL"
    elif abs(price - hist["min_price"]) < 0.01:
        atl_tag = " · AT ATL"
    else:
        atl_tag = f" · ATL ${hist['min_price']:.0f}"

    prev_price = prev_best.get(key)
    delta_tag = ""
    if prev_price is not None:
        delta = price - prev_price
        if delta <= -1.0:
            delta_tag = f" (🔻-${abs(delta):.0f})"
        elif delta >= 1.0:
            delta_tag = f" (🔺+${delta:.0f})"

    src = item["source"]
    url = item.get("url", "")
    src_link = f"[{src}](<{url}>)" if url else src
    return (
        f"{badge} **{item['capacity_tb']}TB {item['family']}**{cond_tag}{stock_tag} — "
        f"**${price:,.2f}** (${pptb:.2f}/TB){delta_tag}{atl_tag} · {src_link}"
    )


def _select_best_by_slot(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick the cheapest orderable listing per (capacity_tb, family), prioritizing sweet spot 16TB-20TB."""
    best: dict[tuple[int, str], dict[str, Any]] = {}
    for item in listings:
        if not _is_item_orderable(item):
            continue
        key = (int(item["capacity_tb"]), item["family"])
        current = best.get(key)
        item_rank = (
            item["price_per_tb"],
            item["price"],
            0 if _resolve_stock_state(item.get("stock_state")) == StockState.IN_STOCK else 1,
        )
        if current is not None:
            current_rank = (
                current["price_per_tb"],
                current["price"],
                0 if _resolve_stock_state(current.get("stock_state")) == StockState.IN_STOCK else 1,
            )
        else:
            current_rank = None
        if current_rank is None or item_rank < current_rank:
            best[key] = item

    def _sort_key(x: dict[str, Any]) -> tuple[int, float, int, str]:
        in_sweet_spot = 0 if x["capacity_tb"] in SWEET_SPOT_CAPACITIES else 1
        return (in_sweet_spot, x["price_per_tb"], x["capacity_tb"], x["family"])

    return sorted(best.values(), key=_sort_key)


def _format_source_footer(
    source_status: dict[str, dict[str, Any]],
    total_oos_count: int = 0,
) -> str:
    """Format compact retailer availability summary without pipe characters."""
    ok_parts = []
    err_parts = []
    any_source_oos = False
    for name, st in source_status.items():
        if st.get("ok"):
            notes: list[str] = [str(st.get("count", 0))]
            oos_cnt = int(st.get("oos_count") or 0)
            if oos_cnt > 0:
                any_source_oos = True
                notes.append(f"{oos_cnt} OOS")
            if st.get("healed"):
                notes.append("healed")
            ok_parts.append(f"{name} ({', '.join(notes)})")
        else:
            err_parts.append(name)
    parts = []
    if ok_parts:
        parts.append(f"Sources: {', '.join(ok_parts)}")
    if total_oos_count > 0 and not any_source_oos:
        parts.append(f"OOS excluded: {total_oos_count}")
    if err_parts:
        parts.append(f"Unavailable: {', '.join(err_parts)}")
    return " · ".join(parts) if parts else "Sources: none"


def format_digest(
    listings: list[dict[str, Any]],
    source_status: dict[str, dict[str, Any]],
    historical_lows: dict[tuple[str, int], dict[str, Any]] | None = None,
    prev_best: dict[tuple[str, int], float] | None = None,
    now_pt: datetime | None = None,
    max_chars: int = MAX_DIGEST_CHARS,
) -> str:
    """Render a Discord-mobile safe digest (no pipe tables, <url> links, PT timestamp, <= 1900 chars)."""
    ts_pt = (now_pt or datetime.now(PT)).strftime("%a %b %d, %Y · %I:%M %p PT")
    hist_lows = historical_lows or {}
    prev_map = prev_best or {}

    header = (
        f"💾 **Weekly Enterprise HDD Monitor** · {ts_pt}\n"
        f"DS1525+ SHR (2x16TB IronWolf Pro, 3 open bays) · "
        f"Good <= ${GOOD_PRICE_PER_TB:.0f}/TB · Target <= ${TARGET_BUY_PER_TB:.0f}/TB"
    )

    if not listings:
        footer = _format_source_footer(source_status)
        msg = f"{header}\n\n⚠️ No matching 16TB CMR drives found this run.\n\n{footer}"
        return msg[:max_chars]

    orderable_listings = [x for x in listings if _is_item_orderable(x)]
    oos_count = len(listings) - len(orderable_listings)
    footer = _format_source_footer(source_status, total_oos_count=oos_count)

    if not orderable_listings:
        msg = (
            f"{header}\n\n"
            f"⚠️ All {oos_count} matching 16TB CMR drives are currently out of stock.\n\n"
            f"{footer}"
        )
        return msg[:max_chars]

    target_buys = [x for x in orderable_listings if x["price_per_tb"] <= TARGET_BUY_PER_TB]
    good_deals = [
        x for x in orderable_listings if TARGET_BUY_PER_TB < x["price_per_tb"] <= GOOD_PRICE_PER_TB
    ]
    best_slots = _select_best_by_slot(orderable_listings)

    sections: list[str] = [header]

    if target_buys:
        lines = [f"🔥 **TARGET BUY (<= ${TARGET_BUY_PER_TB:.0f}/TB)**"]
        for item in target_buys[:4]:
            lines.append(_format_deal_line(item, hist_lows, prev_map))
        sections.append("\n".join(lines))

    if good_deals:
        lines = [f"✅ **GOOD VALUE (<= ${GOOD_PRICE_PER_TB:.0f}/TB)**"]
        for item in good_deals[:4]:
            lines.append(_format_deal_line(item, hist_lows, prev_map))
        sections.append("\n".join(lines))

    if not target_buys and not good_deals:
        sections.append(
            f"⏳ **No deals <= ${GOOD_PRICE_PER_TB:.0f}/TB yet** — tracking cheapest options below:"
        )

    market_lines = ["📊 **Best Observed 16TB Models**"]
    shown_ids = {x["id"] for x in (target_buys[:4] + good_deals[:4])}
    remaining_slots = [x for x in best_slots if x["id"] not in shown_ids]
    if not remaining_slots:
        remaining_slots = best_slots
    for item in remaining_slots[:8]:
        market_lines.append(_format_deal_line(item, hist_lows, prev_map))
    sections.append("\n".join(market_lines))
    sections.append(footer)

    digest = "\n\n".join(sections)
    if len(digest) <= max_chars:
        return digest

    # Trim market_lines from bottom up until the entire digest fits inside max_chars
    while len(digest) > max_chars and len(market_lines) > 2:
        market_lines.pop()
        sections[-2] = "\n".join(market_lines)
        digest = "\n\n".join(sections)

    if len(digest) > max_chars:
        avail = max_chars - len(footer) - 8
        body = "\n\n".join(sections[:-1])
        if avail > 40:
            body = body[: avail - 3].rstrip() + "..."
            digest = f"{body}\n\n{footer}"
        else:
            digest = digest[:max_chars]

    return digest


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------


def run_capture(
    save: bool = True,
    db_path: Path | str = DB_PATH,
    now_pt: datetime | None = None,
    sources: tuple[tuple[str, Callable[[], list[dict[str, Any]]]], ...] | None = None,
    chart_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run one HDD price capture pass, persist to SQLite if save=True, and render digest."""
    current_pt = now_pt or datetime.now(PT)
    today_str = current_pt.strftime("%Y-%m-%d")

    listings, source_status = collect_all_listings(sources=sources)
    any_source_ok = any(st.get("ok") for st in source_status.values())

    if not any_source_ok and not listings:
        err_details = "; ".join(
            f"{name}: {st.get('error')}"
            for name, st in source_status.items()
            if st.get("error")
        )
        return {
            "ok": False,
            "date": today_str,
            "timestamp_pt": current_pt.strftime("%Y-%m-%d %I:%M %p PT"),
            "error": f"All HDD sources failed ({err_details or 'unknown error'})",
            "source_status": source_status,
            "listings": [],
            "saved": False,
            "chart_path": None,
        }

    # Compare against prior historical lows before writing today's observations
    historical_lows = get_historical_lows(db_path=db_path, exclude_date=today_str)
    prev_best = get_previous_best_prices(db_path=db_path, before_date=today_str)

    saved_count = 0
    if save and listings:
        saved_count = record_observations(
            listings,
            observed_date=today_str,
            db_path=db_path,
            observed_ts=int(current_pt.timestamp()),
        )

    # Render price chart (New vs Recertified)
    rendered_chart_path: str | None = None
    try:
        target_chart = chart_path if chart_path is not None else DEFAULT_CHART_PATH
        rendered = render_hdd_price_chart(db_path=db_path, output_path=target_chart)
        if rendered:
            rendered_chart_path = str(rendered)
    except Exception as chart_err:  # noqa: BLE001
        log.warning("Failed to render HDD price chart: %s", chart_err)

    digest = format_digest(
        listings=listings,
        source_status=source_status,
        historical_lows=historical_lows,
        prev_best=prev_best,
        now_pt=current_pt,
    )

    orderable_listings = [x for x in listings if _is_item_orderable(x)]
    target_buys = [x for x in orderable_listings if x["price_per_tb"] <= TARGET_BUY_PER_TB]
    good_deals = [
        x for x in orderable_listings if TARGET_BUY_PER_TB < x["price_per_tb"] <= GOOD_PRICE_PER_TB
    ]

    return {
        "ok": True,
        "date": today_str,
        "timestamp_pt": current_pt.strftime("%Y-%m-%d %I:%M %p PT"),
        "digest": digest,
        "saved": bool(save and listings),
        "saved_count": saved_count,
        "count": len(listings),
        "orderable_count": len(orderable_listings),
        "oos_count": len(listings) - len(orderable_listings),
        "target_buy_count": len(target_buys),
        "good_deal_count": len(good_deals),
        "listings": listings,
        "source_status": source_status,
        "chart_path": rendered_chart_path,
    }


def hdd_monitor(
    action: str = "report",
    days: int = 30,
    db_path: Path | str = DB_PATH,
) -> dict[str, Any]:
    """On-demand HDD monitor interface ('report', 'capture', or 'history')."""
    try:
        if action == "report":
            return run_capture(save=False, db_path=db_path)
        if action == "capture":
            return run_capture(save=True, db_path=db_path)
        if action == "history":
            rows = get_price_history(limit=max(1, days) * 10, db_path=db_path)
            lows = {
                f"{fam} {cap}TB": info
                for (fam, cap), info in sorted(get_historical_lows(db_path=db_path).items())
            }
            return {"ok": True, "history": rows, "historical_lows": lows}
        return {"ok": False, "error": f"Unknown action: {action}"}
    except Exception as exc:
        log.exception("hdd_monitor failed")
        return {"ok": False, "error": repr(exc)}


def main() -> int:
    """CLI entry point for standalone testing and scheduled runs."""
    dry_run = "--dry-run" in sys.argv or "--report" in sys.argv
    post = "--post" in sys.argv
    res = run_capture(save=not dry_run)
    if not res.get("ok"):
        print(f"⚠️ **HDD Monitor Error**: {res.get('error')}", file=sys.stderr)
        return 1
    digest = res.get("digest", "")
    print(digest)
    if post and digest:
        try:
            from tools.outbox import queue_outbox_message

            queue_outbox_message(
                str(HOMELAB_CHANNEL_ID),
                digest,
                source_turn="hdd_monitor",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"⚠️ Failed to queue HDD digest to #homelab: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
