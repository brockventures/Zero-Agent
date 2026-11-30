"""Unit tests for tools/hdd_monitor.py and its sidecars/audit registration.

All network and SerpApi calls are strictly mocked; zero live HTTP requests.
"""

from __future__ import annotations

import inspect
import json
import logging
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import requests

WORKTREE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKTREE_ROOT) in sys.path:
    sys.path.remove(str(WORKTREE_ROOT))
sys.path.insert(0, str(WORKTREE_ROOT))

import tools.hdd_monitor as hm
import tools.sidecar_audit as sa
from tools import bridge_scheduler, sidecars

PT = ZoneInfo("America/Los_Angeles")


@pytest.fixture(autouse=True)
def isolate_hdd_chart_path(tmp_path, monkeypatch):
    chart_file = tmp_path / "test_hdd_price_chart.png"
    monkeypatch.setattr(hm, "DEFAULT_CHART_PATH", chart_file)
    return chart_file


# --------------------------------------------------------------------------
# $/TB math, thresholds, and title parsing
# --------------------------------------------------------------------------


def test_compute_price_per_tb_and_tiers():
    assert hm.compute_price_per_tb(300.0, 20) == 15.0
    assert hm.compute_price_per_tb(289.99, 16) == 18.12
    assert hm.compute_price_per_tb(324.0, 18) == 18.0
    assert hm.compute_price_per_tb(240.0, 16) == 15.0

    assert hm.classify_deal_tier(14.5) == "target_buy"
    assert hm.classify_deal_tier(15.0) == "target_buy"
    assert hm.classify_deal_tier(15.01) == "good"
    assert hm.classify_deal_tier(18.0) == "good"
    assert hm.classify_deal_tier(18.01) == "watch"

    with pytest.raises(ValueError):
        hm.compute_price_per_tb(0, 20)
    with pytest.raises(ValueError):
        hm.compute_price_per_tb(300.0, 0)


def test_normalize_listing_filters_non_target_drives_and_accessories():
    good_iw = hm.normalize_listing(
        {
            "title": "Seagate IronWolf Pro 16TB Enterprise NAS Internal HDD ST16000NT001",
            "price": "$279.99",
            "url": "https://www.amazon.com/dp/B0B94MF4LP",
        },
        source="Amazon",
    )
    assert good_iw is not None
    assert good_iw["family"] == "IronWolf Pro"
    assert good_iw["capacity_tb"] == 16
    assert good_iw["model"] == "ST16000NT001"
    assert good_iw["price"] == 279.99
    assert good_iw["price_per_tb"] == 17.5
    assert good_iw["tier"] == "good"
    assert good_iw["condition"] == "New"

    recert_exos = hm.normalize_listing(
        {
            "title": "Seagate Exos X18 16TB ST16000NM000J Manufacturer Recertified SATA",
            "price": 207.99,
            "url": "https://serverpartdeals.com/products/exos-x18-16tb",
        },
        source="ServerPartDeals",
    )
    assert recert_exos is not None
    assert recert_exos["family"] == "Exos"
    assert recert_exos["condition"] == "Recertified"
    assert recert_exos["price_per_tb"] == 13.0
    assert recert_exos["tier"] == "target_buy"

    wd_red_pro = hm.normalize_listing(
        {
            "title": "Western Digital 16TB WD Red Pro NAS Internal Hard Drive WD161KFGX",
            "price": "$319.99",
            "url": "https://www.bhphotovideo.com/c/product/123",
        },
        source="B&H",
    )
    assert wd_red_pro is not None
    assert wd_red_pro["family"] == "WD Red Pro"
    assert wd_red_pro["capacity_tb"] == 16
    assert wd_red_pro["model"] == "WD161KFGX"

    # Reject non-Pro, non-16TB capacities, accessories, and multi-packs
    assert hm.normalize_listing({"title": "Seagate IronWolf 16TB NAS HDD", "price": "$280"}, "Amazon") is None
    assert hm.normalize_listing({"title": "WD Red Plus 16TB NAS Drive", "price": "$290"}, "Amazon") is None
    assert hm.normalize_listing({"title": "Seagate IronWolf Pro 8TB NAS HDD", "price": "$210"}, "Amazon") is None
    assert hm.normalize_listing({"title": "Seagate IronWolf Pro 20TB NAS HDD", "price": "$349"}, "Amazon") is None
    assert hm.normalize_listing({"title": "Seagate IronWolf Pro 16TB 2-Pack Bundle", "price": "$560"}, "Amazon") is None
    assert hm.normalize_listing({"title": "16TB IronWolf Pro USB Enclosure Case", "price": "$150"}, "Amazon") is None


# --------------------------------------------------------------------------
# Mocked source fetchers & partial-source failure resilience
# --------------------------------------------------------------------------


def test_fetch_amazon_listings_mocked_serpapi():
    def fake_search_amazon(query: str, amazon_domain: str = "amazon.com", limit: int = 10) -> str:
        if "IronWolf Pro" in query:
            return json.dumps({
                "ok": True,
                "products": [
                    {
                        "asin": "B0B94MF4LP",
                        "title": "Seagate IronWolf Pro 16TB Enterprise NAS HDD ST16000NT001",
                        "price": "$289.99",
                        "link": "https://www.amazon.com/dp/B0B94MF4LP?ref=tracking",
                    },
                    {
                        "asin": "B091234567",
                        "title": "USB Hard Drive Enclosure",
                        "price": "$29.99",
                        "link": "https://www.amazon.com/dp/B091234567",
                    },
                ],
            })
        if "Exos" in query:
            return json.dumps({
                "ok": True,
                "products": [
                    {
                        "asin": "B09T123456",
                        "title": "Seagate Exos X18 16TB Enterprise HDD ST16000NM000J",
                        "price": "$239.99",
                        "link": "https://www.amazon.com/dp/B09T123456",
                    }
                ],
            })
        return json.dumps({"ok": False, "error": "CircuitBreaker: daily quota warning"})

    with patch.object(hm, "_get_search_amazon", return_value=fake_search_amazon):
        items = hm.fetch_amazon_listings()

    assert len(items) == 2
    urls = {item["url"] for item in items}
    assert "https://www.amazon.com/dp/B0B94MF4LP" in urls
    assert "https://www.amazon.com/dp/B09T123456" in urls


def test_partial_source_failure_resilience(tmp_path):
    """If ServerPartDeals/B&H/Newegg fail or block, Amazon results still succeed."""
    db_path = tmp_path / "hdd_prices.db"

    def fake_search_amazon(query: str, amazon_domain: str = "amazon.com", limit: int = 10) -> str:
        if "IronWolf Pro" in query:
            return json.dumps({
                "ok": True,
                "products": [
                    {
                        "asin": "B0B94MF4LP",
                        "title": "Seagate IronWolf Pro 16TB NAS HDD ST16000NT001",
                        "price": "$279.99",
                        "link": "https://www.amazon.com/dp/B0B94MF4LP",
                    }
                ],
            })
        return json.dumps({"ok": True, "products": []})

    def fake_requests_get(url: str, *args, **kwargs):
        if "serverpartdeals.com" in url:
            raise requests.exceptions.ConnectTimeout("timed out")
        if "bhphotovideo.com" in url:
            resp = MagicMock()
            resp.raise_for_status.side_effect = requests.exceptions.HTTPError("403 Forbidden")
            return resp
        if "newegg.com" in url:
            raise requests.exceptions.ConnectionError("blocked")
        raise AssertionError(f"Unexpected URL requested: {url}")

    now_pt = datetime(2026, 11, 29, 8, 30, tzinfo=PT)  # Sunday
    with (
        patch.object(hm, "_get_search_amazon", return_value=fake_search_amazon),
        patch.object(hm.requests, "get", side_effect=fake_requests_get),
    ):
        res = hm.run_capture(save=True, db_path=db_path, now_pt=now_pt)

    assert res["ok"] is True
    assert res["count"] == 1
    assert res["saved"] is True
    assert res["source_status"]["Amazon"]["ok"] is True
    assert res["source_status"]["ServerPartDeals"]["ok"] is False
    assert res["source_status"]["B&H"]["ok"] is False
    assert res["source_status"]["Newegg"]["ok"] is False
    assert "Unavailable: ServerPartDeals, B&H, Newegg" in res["digest"]
    assert "16TB IronWolf Pro" in res["digest"]


def test_amazon_failure_still_succeeds_with_secondary_source(tmp_path):
    """If SerpApi fails, valid secondary JSON sources keep the run healthy."""
    db_path = tmp_path / "hdd_prices.db"

    def broken_amazon(*args, **kwargs):
        return json.dumps({"ok": False, "error": "SerpApi HTTP 429"})

    spd_payload = {
        "products": [
            {
                "title": "Seagate Exos X18 16TB ST16000NM000J Manufacturer Recertified",
                "handle": "seagate-exos-x18-16tb",
                "variants": [{"price": "219.99", "available": True}],
            }
        ]
    }
    bh_html = """
    <html><head>
    <script type="application/ld+json">
    {"@type": "ItemList", "itemListElement": [
      {"@type": "ListItem", "item": {
        "@type": "Product",
        "name": "WD Red Pro 16TB NAS Internal Hard Drive WD161KFGX",
        "url": "/c/product/1800001",
        "offers": {"@type": "Offer", "price": "299.00"}
      }}
    ]}
    </script>
    </head></html>
    """

    def fake_requests_get(url: str, *args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if "serverpartdeals.com" in url:
            resp.json.return_value = spd_payload
            return resp
        if "bhphotovideo.com" in url:
            resp.text = bh_html
            return resp
        raise requests.exceptions.HTTPError("Newegg 403")

    now_pt = datetime(2026, 11, 29, 8, 30, tzinfo=PT)
    with (
        patch.object(hm, "_get_search_amazon", return_value=broken_amazon),
        patch.object(hm.requests, "get", side_effect=fake_requests_get),
    ):
        res = hm.run_capture(save=True, db_path=db_path, now_pt=now_pt)

    assert res["ok"] is True
    assert res["count"] == 2
    assert res["source_status"]["Amazon"]["ok"] is False
    assert res["source_status"]["ServerPartDeals"]["ok"] is True
    assert res["source_status"]["B&H"]["ok"] is True
    assert res["source_status"]["Newegg"]["ok"] is False


def test_all_sources_fail_returns_error(tmp_path):
    db_path = tmp_path / "hdd_prices.db"

    def fail_source():
        raise RuntimeError("network blocked")

    sources = (("Amazon", fail_source), ("ServerPartDeals", fail_source))
    res = hm.run_capture(save=True, db_path=db_path, sources=sources)
    assert res["ok"] is False
    assert "All HDD sources failed" in res["error"]
    assert res["saved"] is False


# --------------------------------------------------------------------------
# SQLite history & historical lows
# --------------------------------------------------------------------------


def test_sqlite_price_history_and_historical_lows(tmp_path):
    db_path = tmp_path / "hdd_prices.db"

    week1 = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 304.0,
                "url": "https://www.amazon.com/dp/B0TEST16",
            },
            "Amazon",
        ),
        hm.normalize_listing(
            {
                "title": "Seagate Exos X18 16TB ST16000NM000J",
                "price": 340.0,
                "url": "https://www.amazon.com/dp/B0TEST20",
            },
            "Amazon",
        ),
    ]
    week2 = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 272.0,
                "url": "https://www.amazon.com/dp/B0TEST16",
            },
            "Amazon",
        ),
        hm.normalize_listing(
            {
                "title": "Seagate Exos X18 16TB ST16000NM000J",
                "price": 360.0,
                "url": "https://www.amazon.com/dp/B0TEST20",
            },
            "Amazon",
        ),
    ]

    assert hm.record_observations(week1, "2026-11-15", db_path=db_path, observed_ts=1794760000) == 2
    # Idempotent re-insert for same date replaces instead of duplicating
    assert hm.record_observations(week1, "2026-11-15", db_path=db_path, observed_ts=1794760000) == 2

    prior_lows = hm.get_historical_lows(db_path=db_path, exclude_date="2026-11-22")
    assert prior_lows[("IronWolf Pro", 16)]["min_price"] == 304.0
    assert prior_lows[("Exos", 16)]["min_price"] == 340.0

    # Week 2 run sees new ATL on 16TB IronWolf Pro ($272 < $304) and higher price on 16TB Exos ($360 > $340)
    sources_w2 = (("Amazon", lambda: week2),)
    res = hm.run_capture(
        save=True,
        db_path=db_path,
        now_pt=datetime(2026, 11, 22, 8, 30, tzinfo=PT),
        sources=sources_w2,
    )
    assert res["ok"] is True
    assert "🆕 ATL" in res["digest"]
    assert "ATL $340" in res["digest"]
    assert "🔻-$32" in res["digest"]

    all_lows = hm.get_historical_lows(db_path=db_path)
    assert all_lows[("IronWolf Pro", 16)]["min_price"] == 272.0
    assert all_lows[("Exos", 16)]["min_price"] == 340.0

    hist = hm.get_price_history(family="IronWolf Pro", capacity_tb=16, db_path=db_path)
    assert len(hist) == 2
    assert hist[0]["observed_date"] == "2026-11-22"
    assert hist[0]["min_price"] == 272.0


# --------------------------------------------------------------------------
# Discord mobile-safe formatting
# --------------------------------------------------------------------------


def test_discord_digest_mobile_safe_and_under_1900_chars():
    listings = []
    idx = 0
    for cap in (16,):
        for fam in ("IronWolf Pro", "Exos", "WD Red Pro"):
            idx += 1
            price = round(cap * (14.25 if idx % 3 == 0 else 17.5), 2)
            listings.append(
                hm.normalize_listing(
                    {
                        "title": f"{fam} {cap}TB Enterprise CMR Internal Hard Drive ST{cap}000NM00{idx}",
                        "price": price,
                        "url": f"https://www.amazon.com/dp/B0TEST{idx:04d}",
                    },
                    source="Amazon",
                )
            )
    listings = [x for x in listings if x is not None]
    listings.sort(key=lambda x: x["price_per_tb"])

    digest = hm.format_digest(
        listings=listings,
        source_status={
            "Amazon": {"ok": True, "count": len(listings), "error": None},
            "ServerPartDeals": {"ok": False, "count": 0, "error": "timeout"},
        },
        historical_lows={("IronWolf Pro", 16): {"min_price": 270.0}},
        prev_best={("IronWolf Pro", 16): 289.0},
        now_pt=datetime(2026, 11, 29, 8, 30, tzinfo=PT),
    )

    assert len(digest) <= 1900
    assert "|" not in digest  # No pipe tables
    assert "PT" in digest
    assert "(<https://www.amazon.com/dp/B0TEST" in digest
    assert "TARGET BUY" in digest
    assert "GOOD VALUE" in digest


# --------------------------------------------------------------------------
# Sidecar & auditor registration
# --------------------------------------------------------------------------


def test_sidecars_and_audit_registration(monkeypatch):
    fake_capture = {
        "ok": True,
        "date": "2026-11-29",
        "digest": "💾 **Weekly Enterprise HDD Monitor** · Sun Nov 29, 2026 · 08:30 AM PT",
        "saved": True,
        "count": 3,
    }
    monkeypatch.setattr(hm, "run_capture", lambda save=True: fake_capture)

    queued = []
    with patch("tools.outbox.queue_outbox_message", side_effect=lambda ch, msg, **kw: queued.append((ch, msg, kw))):
        ok, rep, extra = sidecars.run_hdd_monitor(force_digest=True, post_discord=True, save=True)

    assert ok is True
    assert "Weekly Enterprise HDD Monitor" in rep
    assert extra == fake_capture
    assert len(queued) == 1
    assert queued[0][0] == str(hm.HOMELAB_CHANNEL_ID)

    # Verify sidecar_audit hooks against worktree files
    monkeypatch.setattr(sa, "SIDECARS_FILE", WORKTREE_ROOT / "tools" / "sidecars.py")
    assert sa.KNOWN_ALIASES.get("hdd") == "hdd_monitor"
    actions = sa.get_sidecars_py_actions()
    assert "hdd" in actions
    assert "hdd_monitor" in actions
    registered_ids = sa.get_registered_sidecar_job_ids()
    assert "hdd" in registered_ids


# --------------------------------------------------------------------------
# Matplotlib $/TB chart rendering & scheduler integration
# --------------------------------------------------------------------------


def test_render_hdd_price_chart_empty_db(tmp_path):
    """Empty or non-existent DB returns None gracefully without creating files."""
    missing_db = tmp_path / "non_existent.db"
    assert hm.render_hdd_price_chart(missing_db) is None
    assert not missing_db.exists()

    # DB exists but no price_observations table
    empty_db = tmp_path / "empty.db"
    conn = hm.sqlite3.connect(empty_db)
    conn.execute("CREATE TABLE dummy (id INTEGER)")
    conn.close()
    assert hm.render_hdd_price_chart(empty_db) is None

    # price_observations table exists but 0 rows
    conn = hm.init_db(empty_db)
    conn.close()
    assert hm.render_hdd_price_chart(empty_db) is None


def test_render_hdd_price_chart_single_date(tmp_path):
    """Single-date data renders crisp comparison bars with $/TB and total price."""
    db_path = tmp_path / "hdd_prices.db"
    out_chart = tmp_path / "single_date_chart.png"

    listings = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB Enterprise NAS ST16000NT001",
                "price": 279.99,
                "url": "https://www.amazon.com/dp/B0B94MF4LP",
            },
            source="Amazon",
        ),
        hm.normalize_listing(
            {
                "title": "Seagate Exos X18 16TB ST16000NM000J Manufacturer Recertified",
                "price": 207.99,
                "url": "https://serverpartdeals.com/products/exos-16tb",
            },
            source="ServerPartDeals",
        ),
    ]
    hm.record_observations(listings, observed_date="2026-11-29", db_path=db_path)

    res = hm.render_hdd_price_chart(db_path=db_path, output_path=out_chart)
    assert res is not None
    assert res == out_chart
    assert out_chart.exists()
    assert out_chart.stat().st_size > 10_000
    with open(out_chart, "rb") as f:
        header = f.read(8)
    assert header == b"\x89PNG\r\n\x1a\n"


def test_render_hdd_price_chart_multi_date_history(tmp_path):
    """Multi-date data renders dual time-series lines with markers and callouts."""
    db_path = tmp_path / "hdd_prices.db"
    out_chart = tmp_path / "multi_date_chart.png"

    dates = ["2026-11-08", "2026-11-15", "2026-11-22", "2026-11-29"]
    new_prices = [289.99, 284.99, 279.99, 279.99]
    recert_prices = [219.99, 214.99, 209.99, 207.99]

    for d, np_val, rp_val in zip(dates, new_prices, recert_prices):
        items = [
            hm.normalize_listing(
                {
                    "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                    "price": np_val,
                    "url": "https://www.amazon.com/dp/B0B94MF4LP",
                },
                source="Amazon",
            ),
            hm.normalize_listing(
                {
                    "title": "Seagate Exos X18 16TB Manufacturer Recertified",
                    "price": rp_val,
                    "url": "https://serverpartdeals.com/products/exos-16tb",
                },
                source="ServerPartDeals",
            ),
        ]
        hm.record_observations(items, observed_date=d, db_path=db_path)

    res = hm.render_hdd_price_chart(db_path=db_path, output_path=out_chart)
    assert res is not None
    assert out_chart.exists()
    assert out_chart.stat().st_size > 10_000
    with open(out_chart, "rb") as f:
        header = f.read(8)
    assert header == b"\x89PNG\r\n\x1a\n"


def test_render_hdd_price_chart_single_category_only(tmp_path):
    """Gracefully renders when only New or only Recertified exists in DB."""
    db_path = tmp_path / "hdd_prices.db"
    out_chart = tmp_path / "single_category_chart.png"

    items = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 279.99,
                "url": "https://www.amazon.com/dp/B0B94MF4LP",
            },
            source="Amazon",
        )
    ]
    hm.record_observations(items, observed_date="2026-11-29", db_path=db_path)

    res = hm.render_hdd_price_chart(db_path=db_path, output_path=out_chart)
    assert res is not None
    assert out_chart.exists()
    assert out_chart.stat().st_size > 5_000


def test_run_capture_returns_chart_path(tmp_path):
    """run_capture generates chart and returns chart_path in its result dict."""
    db_path = tmp_path / "hdd_prices.db"
    chart_file = tmp_path / "capture_chart.png"

    sample_items = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 279.99,
                "url": "https://www.amazon.com/dp/B0B94MF4LP",
            },
            source="Amazon",
        )
    ]
    sources = (("Amazon", lambda: sample_items),)
    res = hm.run_capture(save=True, db_path=db_path, sources=sources, chart_path=chart_file)
    assert res["ok"] is True
    assert res["chart_path"] == str(chart_file)
    assert chart_file.exists()


def test_sidecars_run_hdd_monitor_preserves_chart_path(monkeypatch, tmp_path):
    """sidecars.run_hdd_monitor preserves chart_path in 3rd tuple element."""
    fake_chart = str(tmp_path / "fake_chart.png")
    fake_capture = {
        "ok": True,
        "date": "2026-11-29",
        "digest": "💾 **Weekly Enterprise HDD Monitor** · Sun Nov 29, 2026",
        "saved": True,
        "count": 2,
        "chart_path": fake_chart,
    }
    monkeypatch.setattr(hm, "run_capture", lambda **kw: fake_capture)

    ok, rep, extra = sidecars.run_hdd_monitor(force_digest=True, post_discord=False, save=True)
    assert ok is True
    assert rep
    assert isinstance(extra, dict)
    assert extra.get("chart_path") == fake_chart


def test_bridge_scheduler_hdd_price_monitor_job():
    """Verify bridge_scheduler executes weekly_hdd_price_monitor handler."""
    source = inspect.getsource(bridge_scheduler.dispatch_scheduled_prompt)
    assert "weekly_hdd_price_monitor" in source
    assert "sidecars.py hdd" in source
    assert "run_hdd_monitor" in source
    assert 'extra.get("chart_path")' in source
    assert "_send_chunked_content(ch, rep, file_path=chart_path)" in source


# --------------------------------------------------------------------------
# Stock states, legacy DB migration, OOS filtering, and LLM self-healing
# --------------------------------------------------------------------------


def test_normalize_listing_stock_states():
    default_item = hm.normalize_listing(
        {
            "title": "Seagate IronWolf Pro 16TB ST16000NT001",
            "price": 279.99,
            "url": "https://www.amazon.com/dp/B0B94MF4LP",
        },
        source="Amazon",
    )
    assert default_item is not None
    assert default_item["stock_state"] == "in_stock"

    oos_bool = hm.normalize_listing(
        {
            "title": "Seagate IronWolf Pro 16TB ST16000NT001",
            "price": 199.99,
            "available": False,
        },
        source="ServerPartDeals",
    )
    assert oos_bool is not None
    assert oos_bool["stock_state"] == "out_of_stock"

    backorder_item = hm.normalize_listing(
        {
            "title": "WD Red Pro 16TB NAS Drive WD161KFGX",
            "price": 289.0,
            "stock_state": "https://schema.org/BackOrder",
        },
        source="B&H",
    )
    assert backorder_item is not None
    assert backorder_item["stock_state"] == "backorder"

    discontinued_item = hm.normalize_listing(
        {
            "title": "Seagate Exos X18 16TB ST16000NM000J",
            "price": 210.0,
            "stock_state": "Discontinued",
        },
        source="Newegg",
    )
    assert discontinued_item is not None
    assert discontinued_item["stock_state"] == "discontinued"


def test_sqlite_stock_state_migration_on_legacy_db(tmp_path):
    """Legacy DBs without stock_state column migrate cleanly via ALTER TABLE."""
    db_path = tmp_path / "legacy_hdd.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE price_observations (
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
            url TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        INSERT INTO price_observations (
            observed_date, observed_ts, source, family, capacity_tb,
            model, condition, title, price, price_per_tb, url
        ) VALUES (
            '2026-11-01', 1793550000, 'Amazon', 'IronWolf Pro', 16,
            'ST16000NT001', 'New', 'Seagate IronWolf Pro 16TB', 299.0, 18.69,
            'https://www.amazon.com/dp/B0B94MF4LP'
        )
        """
    )
    conn.commit()
    conn.close()

    # Chart rendering must also tolerate legacy DB before init_db migration
    chart_out = tmp_path / "legacy_chart.png"
    assert hm.render_hdd_price_chart(db_path=db_path, output_path=chart_out) == chart_out
    assert chart_out.exists()

    migrated = hm.init_db(db_path)
    try:
        cols = {
            r["name"] for r in migrated.execute("PRAGMA table_info(price_observations)")
        }
        assert "stock_state" in cols
        row = migrated.execute("SELECT stock_state FROM price_observations").fetchone()
        assert row["stock_state"] == "in_stock"
    finally:
        migrated.close()

    lows = hm.get_historical_lows(db_path=db_path)
    assert lows[("IronWolf Pro", 16)]["min_price"] == 299.0


def test_serverpartdeals_oos_capture_and_exclusion_from_top_deals(tmp_path):
    """OOS ServerPartDeals products are recorded in DB but excluded from top deals & ATL."""
    db_path = tmp_path / "spd_oos.db"
    spd_payload = {
        "products": [
            {
                "title": "Seagate Exos X18 16TB ST16000NM000J Manufacturer Recertified",
                "handle": "seagate-exos-x18-16tb-oos",
                "variants": [{"price": "159.99", "available": False}],
            },
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001 Enterprise NAS",
                "handle": "seagate-ironwolf-pro-16tb",
                "variants": [
                    {"price": "189.99", "available": False},
                    {"price": "269.99", "available": True},
                ],
            },
        ]
    }

    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = spd_payload

    with patch.object(hm.requests, "get", return_value=resp):
        items = hm.fetch_serverpartdeals_listings()

    assert len(items) == 2
    by_family = {item["family"]: item for item in items}
    assert by_family["Exos"]["stock_state"] == "out_of_stock"
    assert by_family["Exos"]["price"] == 159.99
    assert by_family["IronWolf Pro"]["stock_state"] == "in_stock"
    assert by_family["IronWolf Pro"]["price"] == 269.99

    sources = (("ServerPartDeals", lambda: items),)
    res = hm.run_capture(
        save=True,
        db_path=db_path,
        now_pt=datetime(2026, 11, 29, 8, 30, tzinfo=PT),
        sources=sources,
    )
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["orderable_count"] == 1
    assert res["oos_count"] == 1
    assert res["target_buy_count"] == 0  # Cheap $159.99 OOS must NOT trigger target buy
    assert res["good_deal_count"] == 1
    assert "$159.99" not in res["digest"]
    assert "TARGET BUY" not in res["digest"]
    assert "16TB IronWolf Pro" in res["digest"]
    assert "1 OOS" in res["digest"]
    assert "|" not in res["digest"]
    assert len(res["digest"]) <= 1900

    # All-OOS capture renders cleanly without leaking OOS into deal slots
    oos_only_sources = (("ServerPartDeals", lambda: [by_family["Exos"]]),)
    oos_res = hm.run_capture(
        save=False,
        db_path=db_path,
        now_pt=datetime(2026, 11, 29, 8, 30, tzinfo=PT),
        sources=oos_only_sources,
    )
    assert oos_res["ok"] is True
    assert "currently out of stock" in oos_res["digest"]
    assert "$159.99" not in oos_res["digest"]
    assert "1 OOS" in oos_res["digest"]


def test_json_ld_backorder_preorder_oos_and_multi_offer_preference():
    """JSON-LD parses schema.org availability and prefers cheapest orderable offer."""
    html_doc = """
    <html><head>
    <script type="application/ld+json">
    {"@type": "ItemList", "itemListElement": [
      {"@type": "ListItem", "item": {
        "@type": "Product",
        "name": "WD Red Pro 16TB NAS Internal Hard Drive WD161KFGX",
        "url": "/c/product/wd-backorder",
        "offers": {
          "@type": "Offer",
          "price": "280.00",
          "availability": "https://schema.org/BackOrder"
        }
      }},
      {"@type": "ListItem", "item": {
        "@type": "Product",
        "name": "Seagate Exos X18 16TB ST16000NM000J",
        "url": "/c/product/exos-oos",
        "offers": {
          "@type": "Offer",
          "price": "149.00",
          "availability": "https://schema.org/OutOfStock"
        }
      }},
      {"@type": "ListItem", "item": {
        "@type": "Product",
        "name": "Seagate IronWolf Pro 16TB ST16000NT001",
        "url": "/c/product/iw-multi",
        "offers": [
          {"@type": "Offer", "price": "140.00", "availability": "https://schema.org/OutOfStock"},
          {"@type": "Offer", "price": "275.00", "availability": "https://schema.org/InStock"}
        ]
      }}
    ]}
    </script>
    </head></html>
    """
    parsed = hm._extract_json_ld_products(html_doc, "https://www.bhphotovideo.com", "B&H")
    assert len(parsed) == 3
    by_fam = {x["family"]: x for x in parsed}

    assert by_fam["WD Red Pro"]["stock_state"] == "backorder"
    assert by_fam["WD Red Pro"]["price"] == 280.0
    assert by_fam["Exos"]["stock_state"] == "out_of_stock"
    assert by_fam["Exos"]["price"] == 149.0
    assert by_fam["IronWolf Pro"]["stock_state"] == "in_stock"
    assert by_fam["IronWolf Pro"]["price"] == 275.0

    best = hm._select_best_by_slot(parsed)
    assert [x["family"] for x in best] == ["IronWolf Pro", "WD Red Pro"]

    digest = hm.format_digest(
        listings=parsed,
        source_status={"B&H": {"ok": True, "count": 3, "oos_count": 1, "healed": False, "error": None}},
        now_pt=datetime(2026, 11, 29, 8, 30, tzinfo=PT),
    )
    assert "[Backorder]" in digest
    assert "$149.00" not in digest
    assert "1 OOS" in digest
    assert "|" not in digest


def test_oos_excluded_from_historical_lows_and_previous_best(tmp_path):
    """Out-of-stock and discontinued prices never poison historical lows or deltas."""
    db_path = tmp_path / "atl_oos.db"

    day1 = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 140.0,
                "stock_state": "out_of_stock",
                "url": "https://www.bhphotovideo.com/c/product/1",
            },
            "B&H",
        ),
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 130.0,
                "stock_state": "discontinued",
                "url": "https://www.newegg.com/p/1",
            },
            "Newegg",
        ),
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 280.0,
                "stock_state": "in_stock",
                "url": "https://www.amazon.com/dp/B0TEST16",
            },
            "Amazon",
        ),
    ]
    hm.record_observations(day1, "2026-11-22", db_path=db_path, observed_ts=1795365000)

    lows = hm.get_historical_lows(db_path=db_path, exclude_date="2026-11-29")
    assert lows[("IronWolf Pro", 16)]["min_price"] == 280.0

    prev = hm.get_previous_best_prices(db_path=db_path, before_date="2026-11-29")
    assert prev[("IronWolf Pro", 16)] == 280.0

    day2 = [
        hm.normalize_listing(
            {
                "title": "Seagate IronWolf Pro 16TB ST16000NT001",
                "price": 272.0,
                "stock_state": "in_stock",
                "url": "https://www.amazon.com/dp/B0TEST16",
            },
            "Amazon",
        )
    ]
    res = hm.run_capture(
        save=True,
        db_path=db_path,
        now_pt=datetime(2026, 11, 29, 8, 30, tzinfo=PT),
        sources=(("Amazon", lambda: day2),),
    )
    assert res["ok"] is True
    assert "🆕 ATL" in res["digest"]
    assert "🔻-$8" in res["digest"]


def test_bh_and_newegg_llm_self_healing_fallback(caplog):
    """When JSON-LD yields 0 items on valid HTML, B&H and Newegg fall back to LLM extraction."""
    bh_html = """
    <html><body>
      <div class="product-card">
        <span>Seagate IronWolf Pro 16TB NAS HDD ST16000NT001</span>
        <span>$274.99</span>
        <span>Backordered</span>
      </div>
    </body></html>
    """
    newegg_html = """
    <html><body>
      <div class="item-cell">
        <a href="/p/N82E16822184999">WD Red Pro 16TB NAS Hard Drive WD161KFGX</a>
        <li class="price-current">$268.00</li>
      </div>
    </body></html>
    """
    captcha_html = "<html><body><div>Verify you are human cf-turnstile</div></body></html>"

    def fake_bh_llm(prompt: str) -> dict:
        assert "B&H" in prompt
        return {
            "items": [
                {
                    "title": "Seagate IronWolf Pro 16TB NAS HDD ST16000NT001",
                    "price": 274.99,
                    "url": "/c/product/999001",
                    "stock_state": "backorder",
                },
                {
                    "title": "16TB IronWolf Pro USB Enclosure Case",
                    "price": 150.0,
                    "url": "/c/product/excluded",
                    "stock_state": "in_stock",
                },
            ],
            "suggested_selector": ".product-card",
        }

    def fake_newegg_llm(prompt: str) -> dict:
        assert "Newegg" in prompt
        return {
            "items": [
                {
                    "title": "WD Red Pro 16TB NAS Hard Drive WD161KFGX",
                    "price": 268.0,
                    "url": "/p/N82E16822184999",
                    "stock_state": "in_stock",
                }
            ],
            "suggested_selector": ".item-cell",
        }

    def fake_requests_get(url: str, *args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if "bhphotovideo.com" in url:
            resp.text = bh_html
        elif "newegg.com" in url:
            resp.text = newegg_html
        else:
            raise AssertionError(f"Unexpected URL: {url}")
        return resp

    with (
        caplog.at_level(logging.INFO, logger="hdd_monitor"),
        patch.object(hm.requests, "get", side_effect=fake_requests_get),
    ):
        bh_items = hm.fetch_bh_listings(llm_caller=fake_bh_llm)
        newegg_items = hm.fetch_newegg_listings(llm_caller=fake_newegg_llm)

    assert len(bh_items) == 1
    assert bh_items[0]["family"] == "IronWolf Pro"
    assert bh_items[0]["stock_state"] == "backorder"
    assert bh_items[0]["url"] == "https://www.bhphotovideo.com/c/product/999001"
    assert bh_items[0]["_healed"] is True

    assert len(newegg_items) == 1
    assert newegg_items[0]["family"] == "WD Red Pro"
    assert newegg_items[0]["stock_state"] == "in_stock"
    assert newegg_items[0]["url"] == "https://www.newegg.com/p/N82E16822184999"
    assert newegg_items[0]["_healed"] is True

    assert ".product-card" in caplog.text
    assert ".item-cell" in caplog.text

    listings, source_status = hm.collect_all_listings(
        sources=(("B&H", lambda: bh_items), ("Newegg", lambda: newegg_items))
    )
    assert len(listings) == 2
    assert source_status["B&H"]["healed"] is True
    assert source_status["Newegg"]["healed"] is True
    footer = hm._format_source_footer(source_status)
    assert "B&H (1, healed)" in footer
    assert "Newegg (1, healed)" in footer

    # CAPTCHA HTML must short-circuit without calling LLM
    llm_spy = MagicMock()
    captcha_resp = MagicMock()
    captcha_resp.raise_for_status.return_value = None
    captcha_resp.text = captcha_html
    with patch.object(hm.requests, "get", return_value=captcha_resp):
        blocked_items = hm.fetch_bh_listings(llm_caller=llm_spy)
    assert blocked_items == []
    llm_spy.assert_not_called()
