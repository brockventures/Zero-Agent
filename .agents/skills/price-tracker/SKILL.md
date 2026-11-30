---
name: price-tracker
description: >-
  Reusable price-tracking architecture and core primitives (`tools/price_tracker_core.py`)
  for recurring deal, inventory, and vehicle monitors. Covers granular stock states,
  idempotent SQLite price history, true all-time-low (ATL) verification, relist
  detection, CAPTCHA short-circuiting, and LLM self-healing HTML fallback.
---

# Price Tracker Core & Sidecar Architecture

Use [`tools/price_tracker_core.py`](file:///workspace/tools/price_tracker_core.py) whenever building or maintaining automated price, inventory, or listing monitors (such as `tools/hdd_monitor.py`, `tools/ev9_monitor.py`, and future domain trackers scheduled via `tools/sidecars.py`).

---

## Core Primitives (`tools/price_tracker_core.py`)

### 1. Granular Stock States (`StockState`)

All monitors normalize availability into `StockState(str, Enum)`:

| Value | Orderable (`is_orderable`) | Typical Sources |
| :--- | :---: | :--- |
| `in_stock` | Yes | `schema.org/InStock`, `LimitedAvailability`, `available=True`, `"Add to Cart"` |
| `backorder` | Yes | `schema.org/BackOrder`, `"Backordered"`, `"On Backorder"` |
| `pre_order` | Yes | `schema.org/PreOrder`, `"Pre-Order"`, `"Presale"` |
| `relisted` | Yes | Item returns to active inventory after prior `out_of_stock` / disappearance |
| `out_of_stock` | No | `schema.org/OutOfStock`, `SoldOut`, `available=False`, `"Sold Out"`, `"Currently Unavailable"` |
| `discontinued` | No | `schema.org/Discontinued`, `"No Longer Available"`, `"EOL"` |
| `unknown` | No | Missing or unrecognized status when `available` is also `None` |

Use `normalize_stock_state(raw=..., available=...)` to parse schema.org URLs, retail strings, and Shopify/JSON `available` booleans. When both `raw` and `available` are supplied, a resolved non-`unknown` `raw` value takes precedence over `available`.

---

### 2. SQLite Price History & True All-Time-Low (ATL) Verification

`PriceHistoryStore(db_path)` manages the shared `tracker_price_history` table (`id`, `tracker_name`, `item_key`, `observed_date`, `observed_ts`, `price`, `stock_state`, `source`, `title`, `url`, `meta_json`).

* **Idempotent Daily Snapshots:** `record_observations(tracker_name, items, observed_date, observed_ts=None)` replaces rows for `(tracker_name, observed_date)` inside a single transaction. Each item uses `item_key` (falling back to `vin` or `id`), requires finite `price > 0`, and defaults omitted `stock_state` to `in_stock`. Empty `items` returns `0` without deleting existing data.
* **True ATL Detection:**
  1. Call `get_all_time_lows(tracker_name, exclude_date=today, orderable_only=True)` so out-of-stock or discontinued placeholder prices do not poison historical lows and today's run is not compared against itself.
  2. Compare via `is_true_all_time_low(current_price, prior_low_price, tolerance=0.01)` — returns `False` when `prior_low_price` is `None` (preventing false ATL alerts on first-seen items) and `True` only when `current_price < prior_low_price - tolerance`.
* **Relist Detection:**
  1. Call `get_last_states(tracker_name, before_date=today)`.
  2. Flag an item as `relisted` when its prior observation was `out_of_stock` (or it vanished from active listings and reappeared) and is now orderable.

---

### 3. CAPTCHA Detection & LLM Self-Healing HTML Fallback

Scrapers should pair deterministic HTML/JSON-LD parsers with `extract_listings_with_llm_fallback(...)`:

1. **Deterministic First:** Runs `deterministic_parser(html_text)`. If non-empty, returns `(items, {"healed": False, "blocked": False, "suggested_selector": None})` with zero LLM cost.
2. **CAPTCHA / Bot-Block Short-Circuit:** Calls `detect_captcha_or_block(html_text)` (checks `cf-turnstile`, `captcha`, `access denied`, `robot check`, `perimeterx`, `datadome`, etc.). If blocked, returns `([], {"healed": False, "blocked": True, "suggested_selector": None})` without wasting an LLM call.
3. **Self-Healing Extraction:** Strips `<script>`, `<style>`, `<noscript>`, and HTML tags down to `max_html_chars` (default `8000`) and invokes `call_sidecar_llm_json(job_key="price_tracker_heal", ...)` expecting:
   ```json
   {
     "items": [{"title": "...", "price": 249.99, "url": "...", "stock_state": "in_stock"}],
     "suggested_selector": "div.product-card"
   }
   ```
   Normalizes valid items (`price > 0`, non-empty `title`), logs `suggested_selector` when provided so deterministic parsers can be updated, and catches all exceptions gracefully.

---

## Building or Maintaining a Domain Tracker

1. **Keep Domain Modules Focused:** Domain-specific filtering, ranking, API clients (e.g., MarketCheck for `ev9_monitor.py`, SerpApi + retailer parsers for `hdd_monitor.py`), and Discord digest rendering stay in the domain module under `tools/`.
2. **Preserve `tools/sidecars.py` Entrypoints:** Keep public capture and chart signatures backwards-compatible (`run_capture(...)`, `generate_trend_plot(...)`, etc.).
3. **Safe Schema Evolution:** Existing domain-specific SQLite tables should migrate non-destructively (e.g. `ALTER TABLE` when adding `stock_state`), while `PriceHistoryStore` provides cross-tracker ATL and relist intelligence.
4. **Offline-First Testing:** Unit tests must mock HTTP and LLM calls (relying on `_is_test_fast_mode()` or explicit `llm_caller` injection) and use RFC 5737 documentation addresses (`198.51.100.x`, `203.0.113.x`) without hardcoded private IPs, NAS paths, or PII.
