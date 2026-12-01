"""Unit tests for tools/price_tracker_core.py."""

from __future__ import annotations

import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from price_tracker_core import (
    PriceHistoryStore,
    StockState,
    _strip_html_for_llm,
    detect_captcha_or_block,
    extract_listings_with_llm_fallback,
    is_orderable,
    is_true_all_time_low,
    normalize_stock_state,
)


class TestStockStates:
    def test_schema_org_urls(self) -> None:
        assert normalize_stock_state("https://schema.org/InStock") == StockState.IN_STOCK
        assert normalize_stock_state("http://schema.org/LimitedAvailability") == StockState.IN_STOCK
        assert normalize_stock_state("https://schema.org/OutOfStock") == StockState.OUT_OF_STOCK
        assert normalize_stock_state("https://schema.org/SoldOut") == StockState.OUT_OF_STOCK
        assert normalize_stock_state("https://schema.org/BackOrder") == StockState.BACKORDER
        assert normalize_stock_state("https://schema.org/PreOrder") == StockState.PRE_ORDER
        assert normalize_stock_state("https://schema.org/Discontinued") == StockState.DISCONTINUED

    def test_retail_phrases_and_available_fallback(self) -> None:
        assert normalize_stock_state("In Stock") == StockState.IN_STOCK
        assert normalize_stock_state("Backordered - ships soon") == StockState.BACKORDER
        assert normalize_stock_state("Pre-Order Now") == StockState.PRE_ORDER
        assert normalize_stock_state("Currently Unavailable") == StockState.OUT_OF_STOCK
        assert normalize_stock_state("No longer available") == StockState.DISCONTINUED
        assert normalize_stock_state("Relisted") == StockState.RELISTED

        # available fallback when raw is missing or unknown
        assert normalize_stock_state(None, available=True) == StockState.IN_STOCK
        assert normalize_stock_state(None, available=False) == StockState.OUT_OF_STOCK
        assert normalize_stock_state("mystery", available=False) == StockState.OUT_OF_STOCK
        assert normalize_stock_state(None, available=None) == StockState.UNKNOWN

        # resolved raw takes precedence over available flag
        assert normalize_stock_state("https://schema.org/BackOrder", available=False) == StockState.BACKORDER
        assert normalize_stock_state(StockState.PRE_ORDER, available=False) == StockState.PRE_ORDER

    def test_is_orderable(self) -> None:
        assert is_orderable(StockState.IN_STOCK) is True
        assert is_orderable(StockState.BACKORDER) is True
        assert is_orderable(StockState.PRE_ORDER) is True
        assert is_orderable(StockState.RELISTED) is True
        assert is_orderable("in_stock") is True
        assert is_orderable("https://schema.org/BackOrder") is True

        assert is_orderable(StockState.OUT_OF_STOCK) is False
        assert is_orderable(StockState.DISCONTINUED) is False
        assert is_orderable(StockState.UNKNOWN) is False
        assert is_orderable("out_of_stock") is False


class TestTrueAllTimeLow:
    def test_atl_logic(self) -> None:
        assert is_true_all_time_low(250.0, None) is False
        assert is_true_all_time_low(None, 250.0) is False
        assert is_true_all_time_low(250.0, 250.0) is False
        assert is_true_all_time_low(249.995, 250.0, tolerance=0.01) is False
        assert is_true_all_time_low(249.98, 250.0, tolerance=0.01) is True
        assert is_true_all_time_low(True, 250.0) is False


class TestPriceHistoryStore:
    def test_idempotent_recording_and_invalid_skipping(self, tmp_path: Path) -> None:
        db_path = tmp_path / "prices.db"
        store = PriceHistoryStore(db_path)

        # Empty list creates schema and returns 0
        assert store.record_observations("hdd", [], "2026-11-01") == 0

        written = store.record_observations(
            "hdd",
            [
                {
                    "item_key": "ST16000NT001",
                    "price": 279.99,
                    "stock_state": "in_stock",
                    "source": "B&H",
                    "title": "IronWolf Pro 16TB",
                    "url": "https://example.com/1",
                    "meta": {"capacity_tb": 16},
                },
                {"item_key": "BAD_PRICE", "price": 0},
                {"item_key": "BAD_NONE", "price": None},
                {"price": 199.99},  # missing item_key/vin/id
            ],
            observed_date="2026-11-01",
            observed_ts="2026-11-01T08:00:00Z",
        )
        assert written == 1

        # Re-recording same date replaces existing rows idempotently
        written_again = store.record_observations(
            "hdd",
            [
                {
                    "item_key": "ST16000NT001",
                    "price": 269.99,
                    "source": "B&H",
                }
            ],
            observed_date="2026-11-01",
            observed_ts="2026-11-01T09:00:00Z",
        )
        assert written_again == 1

        lows = store.get_all_time_lows("hdd")
        assert lows["ST16000NT001"]["price"] == 269.99
        assert lows["ST16000NT001"]["stock_state"] == "in_stock"

        # Empty items on subsequent call must NOT wipe prior dates
        assert store.record_observations("hdd", [], "2026-11-02") == 0
        assert "ST16000NT001" in store.get_all_time_lows("hdd")

    def test_atl_orderable_filter_exclude_date_and_last_states(self, tmp_path: Path) -> None:
        store = PriceHistoryStore(tmp_path / "ev9.db")

        store.record_observations(
            "ev9",
            [
                {"vin": "VIN001", "price": 45000, "stock_state": "in_stock"},
                {"vin": "VIN002", "price": 41000, "stock_state": "out_of_stock"},
            ],
            observed_date="2026-11-01",
        )
        store.record_observations(
            "ev9",
            [
                {"vin": "VIN001", "price": 44000, "stock_state": "out_of_stock"},
                {"vin": "VIN002", "price": 43000, "stock_state": "relisted"},
            ],
            observed_date="2026-11-02",
        )
        store.record_observations(
            "ev9",
            [
                {"vin": "VIN001", "price": 43500, "stock_state": "in_stock"},
            ],
            observed_date="2026-11-03",
        )

        # Excluding today (2026-11-03), VIN001's lowest orderable price was 45000 on 2026-11-01
        # (the 44000 out_of_stock entry on 2026-11-02 is ignored when orderable_only=True)
        prior_lows = store.get_all_time_lows("ev9", exclude_date="2026-11-03", orderable_only=True)
        assert prior_lows["VIN001"]["price"] == 45000
        assert prior_lows["VIN002"]["price"] == 43000

        # With orderable_only=False, out_of_stock lows are included
        all_lows = store.get_all_time_lows("ev9", exclude_date="2026-11-03", orderable_only=False)
        assert all_lows["VIN001"]["price"] == 44000
        assert all_lows["VIN002"]["price"] == 41000

        # Last states before 2026-11-03 show VIN001 was out_of_stock on 2026-11-02
        last_states = store.get_last_states("ev9", before_date="2026-11-03")
        assert last_states["VIN001"]["stock_state"] == "out_of_stock"
        assert last_states["VIN001"]["observed_date"] == "2026-11-02"
        assert last_states["VIN002"]["stock_state"] == "relisted"


class TestCaptchaAndLlmFallback:
    def test_detect_captcha_or_block(self) -> None:
        assert detect_captcha_or_block("") is False
        assert detect_captcha_or_block("<html><body><div>IronWolf Pro 16TB $279</div></body></html>") is False
        assert detect_captcha_or_block('<div class="cf-turnstile"></div>') is True
        assert detect_captcha_or_block("<h1>Access Denied</h1>") is True
        assert detect_captcha_or_block("Robot Check - enter characters") is True
        assert detect_captcha_or_block("<script src='https://cdn.datadome.co/tags.js'></script>") is True
        assert detect_captcha_or_block("<script>window._pxAppId='PerimeterX';</script>") is True

    def test_deterministic_hit_skips_llm(self) -> None:
        called = False

        def llm_stub(_prompt: str) -> dict:
            nonlocal called
            called = True
            return {"items": [], "suggested_selector": None}

        items, meta = extract_listings_with_llm_fallback(
            html_text="<html><body><div>$279.99</div></body></html>",
            source="B&H",
            url="https://example.com/hdd",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [{"title": "Exos 16TB", "price": 279.99}],
            llm_caller=llm_stub,
        )
        assert len(items) == 1
        assert items[0]["title"] == "Exos 16TB"
        assert meta == {"healed": False, "blocked": False, "suggested_selector": None}
        assert called is False

    def test_captcha_short_circuits_llm(self) -> None:
        called = False

        def llm_stub(_prompt: str) -> dict:
            nonlocal called
            called = True
            return {"items": [{"title": "Should not run", "price": 100}], "suggested_selector": None}

        items, meta = extract_listings_with_llm_fallback(
            html_text="<html><body>Please complete the cf-turnstile CAPTCHA</body></html>",
            source="Newegg",
            url="https://example.com/newegg",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [],
            llm_caller=llm_stub,
        )
        assert items == []
        assert meta == {"healed": False, "blocked": True, "suggested_selector": None}
        assert called is False

    def test_llm_healed_recovery_strips_scripts_and_normalizes(self) -> None:
        captured_prompts: list[str] = []

        def llm_stub(prompt: str) -> dict:
            captured_prompts.append(prompt)
            return {
                "items": [
                    {
                        "title": "Seagate Exos X18 16TB",
                        "price": "$259.99",
                        "url": "https://example.com/p/exos16",
                        "stock_state": "https://schema.org/BackOrder",
                    },
                    {
                        "title": "WD Red Pro 16TB",
                        "price": 289.0,
                        "stock_state": "unknown",
                    },
                    {"title": "Broken Item", "price": -10},
                ],
                "suggested_selector": "div.new-product-card",
            }

        raw_html = (
            "<html><head><style>.x{color:red}</style>"
            "<script>var secret='ignore_me';</script></head>"
            "<body><div class='new-product-card'>Seagate Exos X18 16TB $259.99 Backorder</div></body></html>"
        )
        items, meta = extract_listings_with_llm_fallback(
            html_text=raw_html,
            source="ServerPartDeals",
            url="https://example.com/spd",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [],
            llm_caller=llm_stub,
            max_html_chars=500,
        )

        assert len(captured_prompts) == 1
        assert "ignore_me" not in captured_prompts[0]
        assert "color:red" not in captured_prompts[0]
        assert "Seagate Exos X18 16TB" in captured_prompts[0]

        assert len(items) == 2
        assert items[0]["stock_state"] == "backorder"
        assert items[0]["price"] == 259.99
        assert items[0]["url"] == "https://example.com/p/exos16"
        assert items[0]["source"] == "ServerPartDeals"
        assert items[1]["stock_state"] == "in_stock"
        assert items[1]["url"] == "https://example.com/spd"

        assert meta == {
            "healed": True,
            "blocked": False,
            "suggested_selector": "div.new-product-card",
        }

    def test_llm_error_and_malformed_response_graceful_fallback(self) -> None:
        def raising_llm(_prompt: str) -> dict:
            raise RuntimeError("boom")

        items, meta = extract_listings_with_llm_fallback(
            html_text="<html><body><div>Some product page</div></body></html>",
            source="B&H",
            url="https://example.com/bh",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [],
            llm_caller=raising_llm,
        )
        assert items == []
        assert meta == {"healed": False, "blocked": False, "suggested_selector": None}

        items2, meta2 = extract_listings_with_llm_fallback(
            html_text="<html><body><div>Some product page</div></body></html>",
            source="B&H",
            url="https://example.com/bh",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [],
            llm_caller=lambda _p: ["not", "a", "dict"],
        )
        assert items2 == []
        assert meta2 == {"healed": False, "blocked": False, "suggested_selector": None}

    def test_default_llm_caller_uses_sidecar_job_key(self, monkeypatch) -> None:
        import llm_sidecar

        import tools.llm_sidecar

        seen: list[tuple[str, str]] = []

        def fake_sidecar(job_key: str, prompt: str, **_kwargs):
            seen.append((job_key, prompt))
            return {
                "items": [{"title": "Seagate IronWolf Pro 16TB", "price": 274.99}],
                "suggested_selector": ".sku-card",
            }

        monkeypatch.setattr(tools.llm_sidecar, "call_sidecar_llm_json", fake_sidecar)
        monkeypatch.setattr(llm_sidecar, "call_sidecar_llm_json", fake_sidecar)

        items, meta = extract_listings_with_llm_fallback(
            html_text="<html><body><div>Seagate IronWolf Pro 16TB $274.99</div></body></html>",
            source="Newegg",
            url="https://example.com/newegg",
            domain_hint="enterprise hard drives",
            deterministic_parser=lambda _h: [],
        )
        assert len(seen) == 1
        assert seen[0][0] == "price_tracker_heal"
        assert len(items) == 1
        assert items[0]["price"] == 274.99
        assert meta["healed"] is True
        assert meta["suggested_selector"] == ".sku-card"

    def test_strip_html_for_llm_preserves_generics_inequalities_and_word_boundaries(self) -> None:
        raw_html = (
            "<html><head><style>.hide{display:none}</style>"
            "<script>var token='secret_script';</script></head>"
            "<body><!-- comment --><noscript><p>no js</p></noscript>"
            "<div>Drive</div><div>Deals</div>"
            "<p>Model Vector<T> &amp; Vector&lt;T&gt; Map<K, V> &lt;span&gt;tag&lt;/span&gt;</p>"
            "<p>Alert price < $500"
        )
        stripped = _strip_html_for_llm(raw_html, max_html_chars=2000)
        assert "secret_script" not in stripped
        assert "display:none" not in stripped
        assert "no js" not in stripped
        assert "comment" not in stripped
        assert "Drive Deals" in stripped
        assert "Vector<T> & Vector<T> Map<K, V>" in stripped
        assert "<span>tag</span>" in stripped
        assert stripped.endswith("Alert price < $500")

        assert _strip_html_for_llm(raw_html, max_html_chars=0) == ""

    def test_llm_fallback_prompt_preserves_generics_and_inequalities(self) -> None:
        captured_prompts: list[str] = []

        def llm_stub(prompt: str) -> dict:
            captured_prompts.append(prompt)
            return {"items": [], "suggested_selector": None}

        extract_listings_with_llm_fallback(
            html_text="<div>Vector<T> unit</div><div>price < $500</div>",
            source="B&H",
            url="https://example.com/bh",
            domain_hint="hardware",
            deterministic_parser=lambda _h: [],
            llm_caller=llm_stub,
        )
        assert len(captured_prompts) == 1
        assert "Vector<T> unit price < $500" in captured_prompts[0]
