"""Unit tests for tools/ev9_monitor.py."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ev9_monitor
from price_tracker_core import PriceHistoryStore, StockState


def _make_listing(
    vin: str = "KNDAFSFS0R6000001",
    price: int = 45000,
    miles: int = 15000,
    trim: str = "Land",
    color: str = "Ocean Blue",
    location: str = "Sample City, CA",
) -> dict[str, Any]:
    return {
        "id": vin,
        "title": f"2024 Kia EV9 {trim}",
        "price": price,
        "miles": miles,
        "trim": trim,
        "color": color,
        "location": location,
        "url": f"https://example.invalid/listings/{vin}",
        "source": "ExampleMotors",
        "vin": vin,
        "carfax_clean_title": True,
        "carfax_1_owner": True,
    }


def _patch_state_paths(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(ev9_monitor, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ev9_monitor, "LISTINGS_FILE", tmp_path / "listings.json")
    monkeypatch.setattr(ev9_monitor, "PRICE_HISTORY_FILE", tmp_path / "price_history.jsonl")
    monkeypatch.setattr(ev9_monitor, "SOLD_FILE", tmp_path / "sold_estimate.jsonl")


class TestDiffListingsATLAndRelist:
    def test_first_seen_initializes_lowest_price_and_stock_state(self) -> None:
        listing = _make_listing(vin="KNDAFSFS0R6000001", price=46500)
        updated, diff = ev9_monitor.diff_listings({}, [listing], "2026-11-01")

        assert len(diff["added"]) == 1
        assert diff["relisted"] == []
        item = updated["KNDAFSFS0R6000001"]
        assert item["first_seen"] == "2026-11-01"
        assert item["last_seen"] == "2026-11-01"
        assert item["status"] == "active"
        assert item["relisted"] is False
        assert item["stock_state"] == StockState.IN_STOCK.value
        assert item["lowest_price_seen"] == 46500
        assert item["lowest_price_date"] == "2026-11-01"
        assert item["is_all_time_low"] is False

    def test_price_drop_sets_true_all_time_low(self) -> None:
        state, _ = ev9_monitor.diff_listings(
            {},
            [_make_listing(vin="KNDAFSFS0R6000002", price=47000)],
            "2026-11-01",
        )
        updated, diff = ev9_monitor.diff_listings(
            state,
            [_make_listing(vin="KNDAFSFS0R6000002", price=44500)],
            "2026-11-02",
        )

        assert len(diff["price_drops"]) == 1
        item = updated["KNDAFSFS0R6000002"]
        assert item["price_delta"] == -2500
        assert item["price_prev"] == 47000
        assert item["is_all_time_low"] is True
        assert item["lowest_price_seen"] == 44500
        assert item["lowest_price_date"] == "2026-11-02"

    def test_bounce_up_then_drop_above_prior_low_is_not_atl(self) -> None:
        vin = "KNDAFSFS0R6000003"
        state, _ = ev9_monitor.diff_listings({}, [_make_listing(vin=vin, price=45000)], "2026-11-01")

        # Price marks up to 48,000 -> prior low stays 45,000
        state, diff_up = ev9_monitor.diff_listings(
            state, [_make_listing(vin=vin, price=48000)], "2026-11-02"
        )
        assert len(diff_up["price_ups"]) == 1
        assert state[vin]["lowest_price_seen"] == 45000
        assert state[vin]["is_all_time_low"] is False

        # Price drops to 46,000 -> still above 45,000 prior low, so NOT ATL
        state, diff_bounce = ev9_monitor.diff_listings(
            state, [_make_listing(vin=vin, price=46000)], "2026-11-03"
        )
        assert len(diff_bounce["price_drops"]) == 1
        assert state[vin]["price_delta"] == -2000
        assert state[vin]["is_all_time_low"] is False
        assert state[vin]["lowest_price_seen"] == 45000
        assert state[vin]["lowest_price_date"] == "2026-11-01"

        # Price drops to 44,000 -> beats 45,000, so TRUE ATL
        state, diff_atl = ev9_monitor.diff_listings(
            state, [_make_listing(vin=vin, price=44000)], "2026-11-04"
        )
        assert len(diff_atl["price_drops"]) == 1
        assert state[vin]["is_all_time_low"] is True
        assert state[vin]["lowest_price_seen"] == 44000
        assert state[vin]["lowest_price_date"] == "2026-11-04"

    def test_relist_detection_across_multiple_gone_runs(self) -> None:
        vin = "KNDAFSFS0R6000004"
        state, _ = ev9_monitor.diff_listings({}, [_make_listing(vin=vin, price=45000)], "2026-11-01")

        # Run 2: disappears -> marked gone
        state, diff_gone = ev9_monitor.diff_listings(state, [], "2026-11-02")
        assert len(diff_gone["gone"]) == 1
        assert state[vin]["status"] == "gone"
        assert state[vin]["lowest_price_seen"] == 45000

        # Run 3: still absent -> retained in state as gone without re-emitting gone
        state, diff_still_gone = ev9_monitor.diff_listings(state, [], "2026-11-03")
        assert diff_still_gone["gone"] == []
        assert vin in state
        assert state[vin]["status"] == "gone"

        # Run 4: returns at a lower price -> relisted + ATL
        state, diff_relist = ev9_monitor.diff_listings(
            state, [_make_listing(vin=vin, price=43500)], "2026-11-04"
        )
        assert len(diff_relist["relisted"]) == 1
        assert len(diff_relist["price_drops"]) == 1
        assert diff_relist["unchanged"] == []
        item = state[vin]
        assert item["status"] == "active"
        assert item["relisted"] is True
        assert item["stock_state"] == StockState.RELISTED.value
        assert item["first_seen"] == "2026-11-01"
        assert item["is_all_time_low"] is True
        assert item["lowest_price_seen"] == 43500

        # Run 5: stays active -> transitions back to normal active stock_state
        state, diff_steady = ev9_monitor.diff_listings(
            state, [_make_listing(vin=vin, price=43500)], "2026-11-05"
        )
        assert diff_steady["relisted"] == []
        assert len(diff_steady["unchanged"]) == 1
        assert state[vin]["relisted"] is False
        assert state[vin]["stock_state"] == StockState.IN_STOCK.value


class TestRunCaptureAndFormatting:
    def test_run_capture_persists_price_history_store(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        _patch_state_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(ev9_monitor, "API_KEY", "test-api-key")

        raw_day1 = [
            {
                "vin": "KNDAFSFS0R6000010",
                "heading": "2024 Kia EV9 Land",
                "price": 46000,
                "miles": 14000,
                "exterior_color": "Ocean Blue",
                "vdp_url": "https://example.invalid/ev9/10",
                "build": {"trim": "Land"},
                "dealer": {"name": "ExampleMotors", "city": "Sample City", "state": "CA"},
            }
        ]
        raw_day2 = [
            {
                **raw_day1[0],
                "price": 44000,
            }
        ]

        # Read-only preview writes nothing
        monkeypatch.setattr(ev9_monitor, "marketcheck_search", lambda: raw_day1)
        preview = ev9_monitor.run_capture(save=False)
        assert preview["ok"] is True
        assert preview["saved"] is False
        assert not (tmp_path / "ev9_price_history.db").exists()
        assert not (tmp_path / "listings.json").exists()

        # Day 1 persisted capture
        monkeypatch.setattr(ev9_monitor, "marketcheck_search", lambda: raw_day1)
        res1 = ev9_monitor.run_capture(save=True)
        assert res1["ok"] is True
        assert res1["counts"]["added"] == 1
        assert res1["counts"]["relisted"] == 0

        db_path = tmp_path / "ev9_price_history.db"
        assert db_path.exists()
        store = PriceHistoryStore(db_path)
        lows = store.get_all_time_lows("ev9")
        assert lows["KNDAFSFS0R6000010"]["price"] == 46000
        assert lows["KNDAFSFS0R6000010"]["stock_state"] == StockState.IN_STOCK.value

        # Day 2 price drop updates store for the same date/run
        monkeypatch.setattr(ev9_monitor, "marketcheck_search", lambda: raw_day2)
        res2 = ev9_monitor.run_capture(save=True)
        assert res2["ok"] is True
        assert res2["counts"]["price_drops"] == 1
        assert "ATL" in res2["digest"]

        lows2 = store.get_all_time_lows("ev9")
        assert lows2["KNDAFSFS0R6000010"]["price"] == 44000

    def test_format_listing_line_and_digest_badges(
        self, monkeypatch: Any, tmp_path: Path
    ) -> None:
        _patch_state_paths(monkeypatch, tmp_path)

        atl_relisted = {
            **_make_listing(vin="KNDAFSFS0R6000020", price=42900),
            "price_delta": -1500,
            "is_all_time_low": True,
            "relisted": True,
            "stock_state": StockState.RELISTED.value,
            "status": "active",
            "first_seen": "2026-11-10",
            "last_seen": "2026-11-20",
        }

        line = ev9_monitor._format_listing_line(atl_relisted)
        assert "[DOWN $1,500]" in line
        assert "ATL" in line
        assert "[Relisted]" in line

        diff = {
            "added": [],
            "relisted": [atl_relisted],
            "price_drops": [atl_relisted],
            "price_ups": [],
            "gone": [],
            "unchanged": [],
        }
        digest = ev9_monitor.format_digest(diff, [atl_relisted], "2026-11-20", [])
        assert "ATL" in digest
        assert "Relisted" in digest
        assert "Price Cuts This Week" in digest
