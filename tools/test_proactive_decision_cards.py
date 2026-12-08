#!/usr/bin/env python3
"""Unit tests for Workday Proactive Decision Cards Engine.

Verifies all 7 event-driven workflows:
1. Comms Action Triage Card (categories, deduplication, event-driven silence, staging)
2. 48h Family Calendar Radar Card (overlaps, <15m tight buffers, prep items, event-driven silence)
3. Afternoon Dinner Pivot Card (unscheduled trigger, collision trigger, nominal silence)
4. Actual Budget Anomaly Card (uncategorized merchants, utility spikes >25%, reserve drift, nominal silence)
5. Weather & Energy Pre-Adjustment Card (rain >=0.25 in, heat >=90F, cold <=38F, nominal silence)
6. Mid-Week Staple & Voice Grocery Card (due staples, voice/task items, nominal silence)
7. Evening PM Hobby Build Card (ForgePlan JSON creation, forge_enqueue staging, nominal silence)
8. CLI entrypoint and helper unit tests
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any
from unittest.mock import patch
import urllib.error
from zoneinfo import ZoneInfo

import pytest

# Ensure tools and workspace on sys.path with worktree prioritization
_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_DIR = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_DIR)]:
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

from tools.forge import init_forge_db

# Re-ensure worktree is at the head of sys.path after forge import
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_DIR)]:
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
if "tools" in sys.modules:
    sys.modules["tools"].__path__ = [str(_CURRENT_DIR)]

from tools.proactive_decision_cards import (
    CHANNEL_BROCK_HOUSE,
    CHANNEL_FINANCES,
    CHANNEL_HOME_ASSISTANT,
    CHANNEL_PROJECTS,
    CHANNEL_SHOPPING,
    CHANNEL_ZERO_CHAT,
    _classify_comms_item,
    _fetch_live_budget_anomalies,
    _fetch_live_weather_data,
    _get_calendar_seen_path,
    _get_ha_credentials,
    _is_dropoff_pickup_block,
    _load_seen_calendar_keys,
    _make_calendar_issue_key,
    _parse_event_datetime,
    _parse_recipe_minutes,
    _save_seen_calendar_keys,
    main,
    run_actual_budget_anomaly_card,
    run_dinner_pivot_card,
    run_evening_pm_build_card,
    run_family_calendar_radar_card,
    run_inbox_rcs_action_triage_card,
    run_midweek_grocery_card,
    run_weather_energy_card,
)

_pdc_module = sys.modules[run_midweek_grocery_card.__module__]

PT = ZoneInfo("America/Los_Angeles")


@pytest.fixture
def test_db(tmp_path: Path) -> Path:
    """Initialize a clean, isolated SQLite forge database for each test."""
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    return db_file


@pytest.fixture
def isolate_triage_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Direct triage_card_seen.json to an isolated temp path."""
    seen_path = tmp_path / "triage_card_seen.json"
    monkeypatch.setenv("TRIAGE_SEEN_FILE_PATH", str(seen_path))
    return seen_path


@pytest.fixture
def isolate_calendar_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Direct calendar_radar_seen.json to an isolated temp path."""
    seen_path = tmp_path / "calendar_radar_seen.json"
    monkeypatch.setenv("CALENDAR_RADAR_SEEN_FILE_PATH", str(seen_path))
    return seen_path


@pytest.fixture
def isolate_forge_plans_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Direct forge_plans/ persistence directory to an isolated temp path."""
    plans_dir = tmp_path / "forge_plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FORGE_PLANS_DIR", str(plans_dir))
    return plans_dir


# ==============================================================================
# Helper Unit Tests
# ==============================================================================
def test_parse_recipe_minutes() -> None:
    # Direct integer and string numbers
    assert _parse_recipe_minutes(45) == 45
    assert _parse_recipe_minutes("30") == 30

    # ISO 8601 duration strings
    assert _parse_recipe_minutes("PT45M") == 45
    assert _parse_recipe_minutes("PT1H") == 60
    assert _parse_recipe_minutes("PT1H30M") == 90
    assert _parse_recipe_minutes("PT2H15M") == 135

    # Human-readable plain text
    assert _parse_recipe_minutes("45 minutes") == 45
    assert _parse_recipe_minutes("1 hr 15 mins") == 75
    assert _parse_recipe_minutes("2 hours") == 120
    assert _parse_recipe_minutes("25 min") == 25

    # Fallback and empty
    assert _parse_recipe_minutes(None) == 0
    assert _parse_recipe_minutes("") == 0
    assert _parse_recipe_minutes("unknown duration") == 0


def test_classify_comms_item() -> None:
    # 1. School/Daycare
    assert _classify_comms_item({"subject": "Preschool early dismissal reminder"}) == "school_daycare"
    assert _classify_comms_item({"snippet": "Please submit kindergarten tuition for next month"}) == "school_daycare"

    # 2. Medical
    assert _classify_comms_item({"subject": "Dr. Smith: Rosie pediatrician checkup"}) == "medical"
    assert _classify_comms_item({"snippet": "New lab results available in MyChart"}) == "medical"

    # 3. Contractor
    assert _classify_comms_item({"subject": "Apex HVAC repair estimate"}) == "contractor"
    assert _classify_comms_item({"snippet": "The plumber can come tomorrow for the service call"}) == "contractor"

    # 4. Package exception
    assert _classify_comms_item({"subject": "UPS Delivery Exception: Action required"}) == "package_exception"
    assert _classify_comms_item({"snippet": "Your package has been delayed due to weather"}) == "package_exception"

    # 5. RSVP
    assert _classify_comms_item({"subject": "Invitation: Leo's 5th Birthday Party RSVP"}) == "rsvp"
    assert _classify_comms_item({"snippet": "Please confirm attendance for the neighborhood potluck"}) == "rsvp"

    # Non-actionable noise
    assert _classify_comms_item({"subject": "Weekly Newsletter", "snippet": "Check out our top 10 articles"}) is None


def test_parse_event_datetime() -> None:
    # All-day date string
    dt_allday, is_all_day = _parse_event_datetime("2026-11-05")
    assert is_all_day is True
    assert dt_allday.tzinfo == PT
    assert dt_allday.year == 2026 and dt_allday.month == 11 and dt_allday.day == 5

    # ISO 8601 with offset (PST is UTC-8 in November)
    dt_timed, is_all_day_timed = _parse_event_datetime("2026-11-05T17:30:00-08:00")
    assert is_all_day_timed is False
    assert dt_timed.hour == 17 and dt_timed.minute == 30


# ==============================================================================
# Workflow 1: Inbox/RCS Action Triage Card Tests
# ==============================================================================
def test_inbox_rcs_triage_silent_when_zero_items(test_db: Path, isolate_triage_seen: Path) -> None:
    """When zero actionable items are detected, card is strictly silent."""
    ok, summary, meta = run_inbox_rcs_action_triage_card(
        slot="morning",
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override=[],
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["detected_items"] == 0


def test_inbox_rcs_triage_filters_non_actionable(test_db: Path, isolate_triage_seen: Path) -> None:
    """Items not matching the 5 actionable categories are ignored."""
    items = [
        {"id": "msg-1", "subject": "Promotional: 50% off pizza", "sender": "deals@promo.com"},
        {"id": "msg-2", "subject": "Substack Daily Digest", "sender": "writer@substack.com"},
    ]
    ok, summary, meta = run_inbox_rcs_action_triage_card(
        slot="morning",
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override=items,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_inbox_rcs_triage_stages_card_and_deduplicates(
    test_db: Path, isolate_triage_seen: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Posts clean direct alert for actionable items, saves seen IDs, and avoids duplicates without staging a card."""
    items = [
        {
            "id": "school-101",
            "source": "gmail",
            "sender": "director@preschool.org",
            "subject": "Preschool early dismissal on Friday at 12:30 PM",
        },
        {
            "id": "med-202",
            "source": "rcs",
            "sender": "Dr. Miller",
            "subject": "Pediatrician immunization appointment confirmation for Rosie",
        },
    ]

    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(
        _pdc_module,
        "_post_channel_message_rest",
        lambda cid, txt: (posted.append((cid, txt)) or 445566),
    )

    # First run: posts direct alert without staging a Decision Card
    ok, summary, meta = run_inbox_rcs_action_triage_card(
        slot="morning",
        test=False,
        db_path=test_db,
        post_to_discord=True,
        items_override=items,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["detected_items"] == 2
    assert meta["discord_message_id"] == 445566
    assert "Preschool" in summary
    assert "Pediatrician" in summary
    assert "**Approve Action:**" not in summary

    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_ZERO_CHAT
    assert "Preschool" in posted[0][1]
    assert "**Approve Action:**" not in posted[0][1]

    # Verify zero rows staged in SQLite
    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0

    # Verify seen file was written
    assert isolate_triage_seen.exists()
    seen_content = json.loads(isolate_triage_seen.read_text())
    assert "school-101" in seen_content["seen_ids"]
    assert "med-202" in seen_content["seen_ids"]

    # Second run with same items: deduplication makes it silent
    ok2, summary2, meta2 = run_inbox_rcs_action_triage_card(
        slot="morning",
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override=items,
    )
    assert ok2 is True
    assert summary2 == ""
    assert meta2["cards_staged"] == 0
    assert meta2["decision_staged"] is False


def test_inbox_rcs_triage_dry_run(test_db: Path, isolate_triage_seen: Path) -> None:
    """Dry run outputs preview summary but does not stage in DB or update seen."""
    items = [{
        "id": "contractor-999",
        "source": "sms",
        "sender": "Apex HVAC",
        "subject": "Contractor estimate ready for heat pump replacement",
    }]

    ok, summary, meta = run_inbox_rcs_action_triage_card(
        slot="commute",
        dry_run=True,
        test=True,
        db_path=test_db,
        items_override=items,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Apex HVAC" in summary

    # DB has 0 rows
    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0
    assert not isolate_triage_seen.exists()


# ==============================================================================
# Workflow 2: 48h Family Calendar Radar Card Tests
# ==============================================================================
def test_calendar_radar_silent_when_no_conflicts(test_db: Path) -> None:
    """Calendar radar is silent when events are spaced out and require no prep."""
    now_pt = datetime.now(PT)
    events = [
        {
            "id": "ev-1",
            "summary": "Team Sync",
            "start": (now_pt + timedelta(hours=3)).isoformat(),
            "end": (now_pt + timedelta(hours=4)).isoformat(),
        },
        {
            "id": "ev-2",
            "summary": "Grocery Run",
            "start": (now_pt + timedelta(hours=6)).isoformat(),
            "end": (now_pt + timedelta(hours=7)).isoformat(),
        },
    ]
    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_calendar_radar_detects_overlap_tight_buffer_and_prep(test_db: Path) -> None:
    """Detects overlap conflict, tight buffer (<15m), and non-party prep keyword without staging cards.

    Birthday/party events are NOT flagged as shopping-list prep items.
    """
    now_pt = datetime.now(PT)
    events: list[dict[str, Any]] = [
        # Event 1 & 2 overlap
        {
            "id": "ev-overlap-1",
            "summary": "Parent Teacher Conference",
            "start": (now_pt + timedelta(hours=2)).isoformat(),
            "end": (now_pt + timedelta(hours=3)).isoformat(),
        },
        {
            "id": "ev-overlap-2",
            "summary": "Dental Cleaning",
            "start": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
            "end": (now_pt + timedelta(hours=3, minutes=30)).isoformat(),
        },
        # Event 3 starts 5m after Event 2 ends (tight buffer < 15m)
        {
            "id": "ev-tight-buffer",
            "summary": "Piano Lesson",
            "start": (now_pt + timedelta(hours=3, minutes=35)).isoformat(),
            "end": (now_pt + timedelta(hours=4, minutes=15)).isoformat(),
        },
        # Event 4: birthday party should NOT be flagged as shopping-list prep
        {
            "id": "ev-party-ignored",
            "summary": "Rosie 4th Birthday Party",
            "start": (now_pt + timedelta(hours=18)).isoformat(),
            "end": (now_pt + timedelta(hours=19)).isoformat(),
        },
        # Event 5: non-party prep item (camp)
        {
            "id": "ev-prep",
            "summary": "Summer Camp Check-in",
            "start": (now_pt + timedelta(hours=20)).isoformat(),
            "end": (now_pt + timedelta(hours=22)).isoformat(),
        },
    ]

    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["read_only_alerts"] == 2
    issues = meta["issues"]
    issue_types = {iss["type"] for iss in issues}
    assert "overlap" in issue_types
    assert "tight_buffer" in issue_types
    assert "prep" in issue_types
    assert "Rosie 4th Birthday Party" not in summary
    assert "Summer Camp Check-in" in summary

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_calendar_radar_dry_run(test_db: Path) -> None:
    now_pt = datetime.now(PT)
    events = [{
        "id": "ev-prep",
        "summary": "Summer Camp Check-in",
        "start": (now_pt + timedelta(hours=10)).isoformat(),
        "end": (now_pt + timedelta(hours=12)).isoformat(),
    }]
    ok, summary, meta = run_family_calendar_radar_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        events_override=events,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Summer Camp Check-in" in summary


def test_calendar_radar_deduplicates_across_consecutive_runs(
    test_db: Path, isolate_calendar_seen: Path
) -> None:
    """Stages card on initial run, updates seen keys, and suppresses duplicates on consecutive run."""
    # Verify deterministic helper key generation and order invariance
    k1 = _make_calendar_issue_key("overlap", ["Sync", "Doctor"], "2026-10-31")
    k2 = _make_calendar_issue_key("overlap", ["Doctor", "Sync"], "2026-10-31")
    assert k1 == k2
    assert len(k1) == 64

    # Verify path resolver and save/load helpers
    assert _get_calendar_seen_path() == isolate_calendar_seen
    _save_seen_calendar_keys({k1}, isolate_calendar_seen)
    assert _load_seen_calendar_keys(isolate_calendar_seen) == {k1}
    # Clear for execution run
    isolate_calendar_seen.unlink()

    now_pt = datetime.now(PT)
    event_prep = {
        "id": "ev-birthday",
        "summary": "Rosie 4th Birthday Party",
        "start": (now_pt + timedelta(hours=18)).isoformat(),
        "end": (now_pt + timedelta(hours=20)).isoformat(),
    }
    event_overlap_1 = {
        "id": "ev-overlap-1",
        "summary": "Doctor Appointment",
        "start": (now_pt + timedelta(hours=5)).isoformat(),
        "end": (now_pt + timedelta(hours=6)).isoformat(),
    }
    event_overlap_2 = {
        "id": "ev-overlap-2",
        "summary": "Contractor Sync",
        "start": (now_pt + timedelta(hours=5, minutes=30)).isoformat(),
        "end": (now_pt + timedelta(hours=6, minutes=30)).isoformat(),
    }
    events = [event_prep, event_overlap_1, event_overlap_2]

    # Run 1: Should detect doctor prep + overlap without staging Decision Cards, write seen file
    ok1, summary1, meta1 = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
    )
    assert ok1 is True
    assert meta1["cards_staged"] == 0
    assert meta1["decision_staged"] is False
    assert meta1["read_only_alerts"] == 1
    assert len(meta1["issues"]) == 2
    assert "Rosie 4th Birthday Party" not in summary1
    assert isolate_calendar_seen.exists()

    seen_data = json.loads(isolate_calendar_seen.read_text(encoding="utf-8"))
    assert "seen_keys" in seen_data
    assert len(seen_data["seen_keys"]) >= 2

    # Run 2: Exact same events on next run -> all issues filtered out -> silent exit
    ok2, summary2, meta2 = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
    )
    assert ok2 is True
    assert summary2 == ""
    assert meta2["cards_staged"] == 0
    assert meta2["read_only_alerts"] == 0
    assert meta2["issues"] == []

    # Run 3: Introduce a new event with prep keyword within 24h
    new_event = {
        "id": "ev-camp",
        "summary": "Soccer Camp Registration",
        "start": (now_pt + timedelta(hours=21)).isoformat(),
        "end": (now_pt + timedelta(hours=22)).isoformat(),
    }
    events_with_new = events + [new_event]

    ok3, summary3, meta3 = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_with_new,
    )
    assert ok3 is True
    assert meta3["cards_staged"] == 0
    assert meta3["decision_staged"] is False
    # Only the new soccer camp issue should be reported
    assert len(meta3["issues"]) == 1
    assert "Soccer Camp" in meta3["issues"][0]["title"]


def test_calendar_radar_dedup_bypassed_without_seen_env(
    test_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When test=True and CALENDAR_RADAR_SEEN_FILE_PATH is not set, dedup is bypassed."""
    monkeypatch.delenv("CALENDAR_RADAR_SEEN_FILE_PATH", raising=False)
    now_pt = datetime.now(PT)
    events = [{
        "id": "ev-prep",
        "summary": "Summer Camp Check-in",
        "start": (now_pt + timedelta(hours=12)).isoformat(),
        "end": (now_pt + timedelta(hours=14)).isoformat(),
    }]
    # Run twice
    ok1, _, meta1 = run_family_calendar_radar_card(
        test=True, db_path=test_db, post_to_discord=False, events_override=events
    )
    ok2, _, meta2 = run_family_calendar_radar_card(
        test=True, db_path=test_db, post_to_discord=False, events_override=events
    )
    assert ok1 is True and ok2 is True
    assert meta1["cards_staged"] == 0
    assert meta2["cards_staged"] == 0
    assert len(meta1["issues"]) == 1
    assert len(meta2["issues"]) == 1


def test_calendar_radar_ignores_events_beyond_24h(test_db: Path) -> None:
    """Events starting outside the 24h scan window are ignored by default."""
    now_pt = datetime.now(PT)
    events = [
        {
            "id": "ev-within",
            "summary": "Team Sync",
            "start": (now_pt + timedelta(hours=4)).isoformat(),
            "end": (now_pt + timedelta(hours=5)).isoformat(),
        },
        {
            "id": "ev-outside-prep",
            "summary": "Dentist Appointment",
            "start": (now_pt + timedelta(hours=30)).isoformat(),
            "end": (now_pt + timedelta(hours=31)).isoformat(),
        },
        {
            "id": "ev-outside-camp",
            "summary": "Summer Camp Check-in",
            "start": (now_pt + timedelta(hours=35)).isoformat(),
            "end": (now_pt + timedelta(hours=37)).isoformat(),
        },
    ]

    # Default 24h window -> ignores +30h and +35h events
    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["read_only_alerts"] == 0
    assert meta["issues"] == []

    # Expanding window to 48h picks up both outside events without staging cards
    ok_48, summary_48, meta_48 = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events,
        window_hours=48,
    )
    assert ok_48 is True
    assert meta_48["cards_staged"] == 0
    assert len(meta_48["issues"]) == 2


def test_calendar_radar_parent_aware_overlap_suppressed(test_db: Path) -> None:
    """Overlapping events assigned to Ryan and Emily (divide-and-conquer) do not trigger an overlap alert."""
    now_pt = datetime.now(PT)
    events_cross_parents = [
        {
            "id": "ev-ryan",
            "summary": "Isaac pickup (Ryan)",
            "start": (now_pt + timedelta(hours=2)).isoformat(),
            "end": (now_pt + timedelta(hours=3)).isoformat(),
        },
        {
            "id": "ev-emily",
            "summary": "Rosie gymnastics (Emily)",
            "start": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
            "end": (now_pt + timedelta(hours=3, minutes=30)).isoformat(),
        },
    ]

    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_cross_parents,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["read_only_alerts"] == 0
    assert meta["issues"] == []

    # Same parent collision (both Ryan) DOES trigger an overlap alert
    events_same_parent = [
        {
            "id": "ev-ryan-1",
            "summary": "Isaac pickup (Ryan)",
            "start": (now_pt + timedelta(hours=2)).isoformat(),
            "end": (now_pt + timedelta(hours=3)).isoformat(),
        },
        {
            "id": "ev-ryan-2",
            "summary": "Hardware Store Run (Ryan)",
            "start": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
            "end": (now_pt + timedelta(hours=3, minutes=30)).isoformat(),
        },
    ]
    ok_same, _, meta_same = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_same_parent,
    )
    assert ok_same is True
    assert meta_same["cards_staged"] == 0
    assert meta_same["read_only_alerts"] == 1
    assert "Overlap" in meta_same["issues"][0]["title"]

    # At least one unassigned parent collision DOES trigger an overlap alert
    events_unassigned = [
        {
            "id": "ev-ryan-3",
            "summary": "Isaac pickup (Ryan)",
            "start": (now_pt + timedelta(hours=2)).isoformat(),
            "end": (now_pt + timedelta(hours=3)).isoformat(),
        },
        {
            "id": "ev-unassigned",
            "summary": "Appliance Delivery",
            "start": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
            "end": (now_pt + timedelta(hours=3, minutes=30)).isoformat(),
        },
    ]
    ok_un, _, meta_un = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_unassigned,
    )
    assert ok_un is True
    assert meta_un["cards_staged"] == 0
    assert meta_un["read_only_alerts"] == 1


def test_calendar_radar_back_to_back_dropoff_and_same_location_suppressed(test_db: Path) -> None:
    """Back-to-back dropoff/pickup chains, same-location, and cross-parent transitions do not trigger tight buffers."""
    now_pt = datetime.now(PT)

    # 1. Consecutive dropoff blocks
    events_dropoff = [
        {
            "id": "ev-dropoff-1",
            "summary": "Isaac-Rafaela dropoff",
            "start": (now_pt + timedelta(hours=1)).isoformat(),
            "end": (now_pt + timedelta(hours=1, minutes=5)).isoformat(),
        },
        {
            "id": "ev-dropoff-2",
            "summary": "Rosie dropoff",
            "start": (now_pt + timedelta(hours=1, minutes=5)).isoformat(),
            "end": (now_pt + timedelta(hours=1, minutes=20)).isoformat(),
        },
    ]
    ok, _, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_dropoff,
    )
    assert ok is True
    assert meta["read_only_alerts"] == 0
    assert meta["cards_staged"] == 0

    # 2. Same location transitions (<15m)
    events_same_loc = [
        {
            "id": "ev-loc-1",
            "summary": "Guitar Lesson",
            "location": "Community Center Room 101",
            "start": (now_pt + timedelta(hours=3)).isoformat(),
            "end": (now_pt + timedelta(hours=4)).isoformat(),
        },
        {
            "id": "ev-loc-2",
            "summary": "Chess Club",
            "location": "Community Center Room 101",
            "start": (now_pt + timedelta(hours=4, minutes=5)).isoformat(),
            "end": (now_pt + timedelta(hours=5)).isoformat(),
        },
    ]
    ok_loc, _, meta_loc = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_same_loc,
    )
    assert ok_loc is True
    assert meta_loc["read_only_alerts"] == 0

    # 3. Cross-parent transition (<15m)
    events_cross_parent = [
        {
            "id": "ev-cp-1",
            "summary": "Swim Practice (Ryan)",
            "start": (now_pt + timedelta(hours=6)).isoformat(),
            "end": (now_pt + timedelta(hours=7)).isoformat(),
        },
        {
            "id": "ev-cp-2",
            "summary": "Dance Class (Emily)",
            "start": (now_pt + timedelta(hours=7, minutes=5)).isoformat(),
            "end": (now_pt + timedelta(hours=8)).isoformat(),
        },
    ]
    ok_cp, _, meta_cp = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_cross_parent,
    )
    assert ok_cp is True
    assert meta_cp["read_only_alerts"] == 0

    # 4. Genuine tight buffer between different locations with same parent
    events_genuine_tight = [
        {
            "id": "ev-gt-1",
            "summary": "Piano Lesson (Ryan)",
            "location": "Music Academy",
            "start": (now_pt + timedelta(hours=8)).isoformat(),
            "end": (now_pt + timedelta(hours=9)).isoformat(),
        },
        {
            "id": "ev-gt-2",
            "summary": "Karate (Ryan)",
            "location": "Dojo Downtown",
            "start": (now_pt + timedelta(hours=9, minutes=5)).isoformat(),
            "end": (now_pt + timedelta(hours=10)).isoformat(),
        },
    ]
    ok_gt, _, meta_gt = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_genuine_tight,
    )
    assert ok_gt is True
    assert meta_gt["read_only_alerts"] == 1
    assert "Tight buffer" in meta_gt["issues"][0]["title"]


def test_calendar_radar_self_overlap_deduplication_and_dropoff_typo_tolerance(test_db: Path) -> None:
    """Duplicate events across multiple calendars do not self-overlap, and dropoff typos ('droppff') suppress tight buffers."""
    now_pt = datetime.now(PT)

    # 1. Verify _is_dropoff_pickup_block tolerates 'droppff', 'dropff', 'Isaac-Rafaela', and <=10m duration blocks
    assert _is_dropoff_pickup_block({"summary": "Rosie dropoff"}) is True
    assert _is_dropoff_pickup_block({"summary": "Isaac droppff"}) is True
    assert _is_dropoff_pickup_block({"summary": "Isaac dropff"}) is True
    assert _is_dropoff_pickup_block({"summary": "Isaac-Rafaela"}) is True
    assert _is_dropoff_pickup_block({
        "summary": "Morning Check-in",
        "start_dt": now_pt,
        "end_dt": now_pt + timedelta(minutes=5),
    }) is True
    assert _is_dropoff_pickup_block({"summary": "Team Sync"}) is False

    # 2. Duplicate events with same ID or identical summary+start+end across personal & family calendars
    shared_start = (now_pt + timedelta(hours=2)).isoformat()
    shared_end = (now_pt + timedelta(hours=2, minutes=10)).isoformat()
    events_multi_calendar = [
        {
            "id": "h81m07ba0d5kemgppka6emtqrn_20261105T160500Z",
            "summary": "Rosie dropoff",
            "start": shared_start,
            "end": shared_end,
        },
        {
            "id": "h81m07ba0d5kemgppka6emtqrn_20261105T160500Z",
            "summary": "Rosie dropoff",
            "start": shared_start,
            "end": shared_end,
        },
        #Followed 5 minutes later by 'Isaac droppff' duplicated with different IDs but identical summary+start+end
        {
            "id": "cal-personal-isaac",
            "summary": "Isaac droppff",
            "start": (now_pt + timedelta(hours=2, minutes=15)).isoformat(),
            "end": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
        },
        {
            "id": "cal-family-isaac",
            "summary": "  isaac droppff  ",
            "start": (now_pt + timedelta(hours=2, minutes=15)).isoformat(),
            "end": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
        },
    ]

    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=events_multi_calendar,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["read_only_alerts"] == 0
    assert meta["issues"] == []


def test_calendar_radar_nov_5_6_live_handoff_and_pickup_regression(test_db: Path) -> None:
    """Regression test for Nov 5-6 live event payload:
    1. 'Isaac pickup' duplicated across Ryan + Family calendars does not self-overlap.
    2. 'Isaac-Rafaela' (08:00-08:05 AM, 5m morning handoff) followed by 'Rosie dropoff' (08:05-08:10 AM)
       does not trigger a 0m Tight Buffer alert.
    3. 'Isaac pickup' (5:00-5:05 PM, 5m pickup reminder) overlapping with 'Rosie's birthday party!' (5:00-7:00 PM)
       does not trigger a false Overlap alert, while still staging the birthday party prep card.
    """
    now_pt = datetime.now(PT)
    base_morning = (now_pt + timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    base_evening = base_morning + timedelta(hours=9)

    live_events = [
        # 1. Duplicate 'Isaac pickup' across Ryan + Family calendars
        {
            "id": "ryan-cal-isaac-pickup",
            "summary": "Isaac pickup",
            "start": base_evening.isoformat(),
            "end": (base_evening + timedelta(minutes=5)).isoformat(),
        },
        {
            "id": "family-cal-isaac-pickup",
            "summary": "Isaac pickup",
            "start": base_evening.isoformat(),
            "end": (base_evening + timedelta(minutes=5)).isoformat(),
        },
        # 2. 'Isaac-Rafaela' (5m morning handoff) back-to-back with 'Rosie dropoff' (0m gap)
        {
            "id": "ev-isaac-rafaela",
            "summary": "Isaac-Rafaela",
            "start": base_morning.isoformat(),
            "end": (base_morning + timedelta(minutes=5)).isoformat(),
        },
        {
            "id": "ev-rosie-dropoff",
            "summary": "Rosie dropoff",
            "start": (base_morning + timedelta(minutes=5)).isoformat(),
            "end": (base_morning + timedelta(minutes=10)).isoformat(),
        },
        # 3. 'Rosie's birthday party!' (2h event) overlapping with 5m 'Isaac pickup'
        {
            "id": "ev-rosie-bday-party",
            "summary": "Rosie's birthday party!",
            "start": base_evening.isoformat(),
            "end": (base_evening + timedelta(hours=2)).isoformat(),
        },
    ]

    ok, summary, meta = run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=live_events,
    )
    assert ok is True
    # Zero read-only overlap or tight buffer timing alerts, and birthday party is NOT flagged as shopping-list prep
    assert meta["read_only_alerts"] == 0
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["issues"] == []
    assert summary == ""


def test_bridge_scheduler_reloads_proactive_decision_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify bridge_scheduler._reload_proactive_decision_cards reloads proactive_decision_cards module."""
    import importlib
    import tools.bridge_scheduler as bs
    import tools.proactive_decision_cards as pdc

    reload_Targets: list[Any] = []
    orig_reload = importlib.reload

    def spy_reload(mod: Any) -> Any:
        reload_Targets.append(getattr(mod, "__name__", str(mod)))
        return orig_reload(mod)

    monkeypatch.setattr(importlib, "reload", spy_reload)
    monkeypatch.setattr(
        "tools.sidecars.run_family_calendar_radar_card",
        lambda **kw: (True, "", {"cards_staged": 0, "read_only_alerts": 0}),
    )

    ok, rep, details = bs.run_family_calendar_radar_card(dry_run=True, test=True, post_to_discord=False)
    assert ok is True
    assert any("proactive_decision_cards" in name for name in reload_Targets)
    assert pdc is not None


def test_calendar_radar_read_only_timing_alerts_dispatch(
    test_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Genuine tight buffers and overlaps post clean direct alerts to #brock-house without creating forge_decisions rows."""
    posted: list[tuple[int, str]] = []

    def mock_post_direct(channel_id: int, content: str) -> int:
        posted.append((channel_id, content))
        return 778899

    monkeypatch.setattr(_pdc_module, "_post_channel_message_rest", mock_post_direct)

    now_pt = datetime.now(PT)
    events = [
        # Overlapping unassigned events
        {
            "id": "ev-1",
            "summary": "Quarterly Review",
            "start": (now_pt + timedelta(hours=2)).isoformat(),
            "end": (now_pt + timedelta(hours=3)).isoformat(),
        },
        {
            "id": "ev-2",
            "summary": "Strategy Sync",
            "start": (now_pt + timedelta(hours=2, minutes=30)).isoformat(),
            "end": (now_pt + timedelta(hours=3, minutes=30)).isoformat(),
        },
        # Tight buffer unassigned event (10m gap)
        {
            "id": "ev-3",
            "summary": "Coffee Chat",
            "start": (now_pt + timedelta(hours=3, minutes=40)).isoformat(),
            "end": (now_pt + timedelta(hours=4, minutes=10)).isoformat(),
        },
    ]

    ok, summary, meta = run_family_calendar_radar_card(
        test=False,
        db_path=test_db,
        post_to_discord=True,
        events_override=events,
    )

    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["read_only_alerts"] == 2
    assert meta["discord_message_id"] == 778899
    assert len(meta["issues"]) == 2

    # Zero rows staged in database
    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0

    # Clean direct markdown alert posted once to #brock-house
    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_BROCK_HOUSE
    assert "24h Family Calendar Radar" in posted[0][1]
    assert "Quarterly Review" in posted[0][1]
    assert "Strategy Sync" in posted[0][1]



# ==============================================================================
# Workflow 3: Afternoon Dinner Pivot Card Tests
# ==============================================================================
def test_dinner_pivot_silent_when_nominal_short_recipe(test_db: Path) -> None:
    """Dinner pivot remains silent when recipe is short (<=30m), even with 2 evening events."""
    now_pt = datetime.now(PT)
    today = now_pt.date()
    events = [
        {
            "summary": "Rosie Swim Lesson",
            "start": datetime(today.year, today.month, today.day, 16, 45, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 17, 30, tzinfo=PT).isoformat(),
        },
        {
            "summary": "Cub Scouts Meeting",
            "start": datetime(today.year, today.month, today.day, 18, 0, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 19, 0, tzinfo=PT).isoformat(),
        },
    ]
    plan = {"name": "Quick Lemon Herb Salmon", "total_time": 20}

    ok, summary, meta = run_dinner_pivot_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        plan_override=plan,
        events_override=events,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_dinner_pivot_silent_when_single_evening_event_long_recipe(test_db: Path) -> None:
    """Dinner pivot remains silent when only 1 evening event exists, despite a long recipe."""
    now_pt = datetime.now(PT)
    today = now_pt.date()
    events = [{
        "summary": "Evening Walk",
        "start": datetime(today.year, today.month, today.day, 17, 0, tzinfo=PT).isoformat(),
        "end": datetime(today.year, today.month, today.day, 17, 45, tzinfo=PT).isoformat(),
    }]
    plan = {"name": "Slow-Cooker Beef Short Ribs", "total_time": 90}

    ok, summary, meta = run_dinner_pivot_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        plan_override=plan,
        events_override=events,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_dinner_pivot_silent_when_unscheduled(test_db: Path) -> None:
    """Dinner pivot remains silent when dinner is unscheduled in Mealie."""
    plan = {"unscheduled": True}

    ok, summary, meta = run_dinner_pivot_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        plan_override=plan,
        events_override=[],
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["scheduled"] is False


def test_dinner_pivot_stages_card_on_density_collision(
    test_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dinner pivot posts clean direct alert to #brock-house when >=2 evening events collide with >30m recipe."""
    now_pt = datetime.now(PT)
    today = now_pt.date()
    events = [
        {
            "summary": "Soccer Practice",
            "start": datetime(today.year, today.month, today.day, 16, 30, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 17, 30, tzinfo=PT).isoformat(),
        },
        {
            "summary": "School Board Meeting",
            "start": datetime(today.year, today.month, today.day, 18, 0, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 19, 30, tzinfo=PT).isoformat(),
        },
    ]
    plan = {"name": "Homemade Lasagna", "total_time": 60}

    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(
        _pdc_module,
        "_post_channel_message_rest",
        lambda cid, txt: (posted.append((cid, txt)) or 223344),
    )

    ok, summary, meta = run_dinner_pivot_card(
        test=False,
        db_path=test_db,
        post_to_discord=True,
        plan_override=plan,
        events_override=events,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["discord_message_id"] == 223344
    assert "Homemade Lasagna" in summary
    assert "Soccer Practice" in summary
    assert "**Approve Action:**" not in summary

    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_BROCK_HOUSE
    assert "Homemade Lasagna" in posted[0][1]
    assert "**Approve Action:**" not in posted[0][1]

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_dinner_pivot_dry_run(test_db: Path) -> None:
    now_pt = datetime.now(PT)
    today = now_pt.date()
    events = [
        {
            "summary": "Soccer Practice",
            "start": datetime(today.year, today.month, today.day, 16, 30, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 17, 30, tzinfo=PT).isoformat(),
        },
        {
            "summary": "School Board Meeting",
            "start": datetime(today.year, today.month, today.day, 18, 0, tzinfo=PT).isoformat(),
            "end": datetime(today.year, today.month, today.day, 19, 30, tzinfo=PT).isoformat(),
        },
    ]
    plan = {"name": "Homemade Lasagna", "total_time": 60}
    ok, summary, meta = run_dinner_pivot_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        plan_override=plan,
        events_override=events,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Homemade Lasagna" in summary


# ==============================================================================
# Workflow 4: Actual Budget Anomaly Card Tests
# ==============================================================================
def test_actual_budget_anomaly_silent_when_zero_anomalies(test_db: Path) -> None:
    """When zero budget anomalies are detected, the workflow returns silently."""
    ok, summary, meta = run_actual_budget_anomaly_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        anomalies_override=[],
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["anomalies"] == []


def test_actual_budget_anomaly_stages_card_for_uncategorized_and_spike(
    test_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Detects uncategorized merchants, utility spikes (>25%), and cash reserve drift and posts directly to #finances."""
    anomalies = [
        {
            "type": "uncategorized_merchant",
            "merchant": "Pacific Hardware Supply",
            "amount": 78.45,
            "account": "Chase Checking",
        },
        {
            "type": "utility_spike",
            "merchant": "CleanPower Electric",
            "amount": 340.00,
            "baseline": 250.00,
            # (340 - 250) / 250 = 36% spike (>25%)
        },
        {
            "type": "cash_reserve_drift",
            "account": "Primary Operating Reserve",
            "current_balance": 7500.00,
            "target_floor": 10000.00,
            "drift_amount": -2500.00,
        },
    ]

    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(
        _pdc_module,
        "_post_channel_message_rest",
        lambda cid, txt: (posted.append((cid, txt)) or 334455),
    )

    ok, summary, meta = run_actual_budget_anomaly_card(
        test=False,
        db_path=test_db,
        post_to_discord=True,
        anomalies_override=anomalies,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["discord_message_id"] == 334455
    assert len(meta["anomalies"]) == 3
    assert "Pacific Hardware" in summary
    assert "CleanPower Electric" in summary
    assert "Primary Operating Reserve" in summary

    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_FINANCES
    assert "Pacific Hardware" in posted[0][1]

    # Verify zero rows staged in SQLite
    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_actual_budget_anomaly_ignores_nominal_utility_increase(test_db: Path) -> None:
    """Utility increase of <=25% is ignored as nominal variance."""
    anomalies = [
        {
            "type": "utility_spike",
            "merchant": "City Water Utility",
            "amount": 115.00,
            "baseline": 100.00,
            "spike_pct": 15.0,  # 15% <= 25% threshold
        }
    ]

    ok, summary, meta = run_actual_budget_anomaly_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        anomalies_override=anomalies,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_actual_budget_anomaly_dry_run(test_db: Path) -> None:
    """Dry run outputs preview summary without DB insertion."""
    anomalies = [{
        "type": "uncategorized_merchant",
        "merchant": "Neighborhood Bakery",
        "amount": 22.50,
        "account": "Debit",
    }]
    ok, summary, meta = run_actual_budget_anomaly_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        anomalies_override=anomalies,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Neighborhood Bakery" in summary

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_actual_budget_anomaly_live_fetcher_fallback_and_read(
    test_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies safe fallback when anomalies file is missing or invalid, and staging when file exists."""
    missing_file = tmp_path / "nonexistent_anomalies.json"
    monkeypatch.setenv("ACTUAL_ANOMALIES_FILE_PATH", str(missing_file))

    # Missing file returns [] safely
    assert _fetch_live_budget_anomalies() == []

    # Invalid JSON returns [] safely
    missing_file.write_text("invalid json content", encoding="utf-8")
    assert _fetch_live_budget_anomalies() == []

    # Nominal run when live file has 0 anomalies
    missing_file.write_text("[]", encoding="utf-8")
    ok, summary, meta = run_actual_budget_anomaly_card(test=False, db_path=test_db, post_to_discord=False)
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0

    # Populated file stages Decision Card
    valid_anomalies = [
        {
            "type": "uncategorized_merchant",
            "merchant": "Electrician Express",
            "amount": 185.00,
            "account": "Checking",
        }
    ]
    missing_file.write_text(json.dumps(valid_anomalies), encoding="utf-8")
    assert len(_fetch_live_budget_anomalies()) == 1

    ok2, summary2, meta2 = run_actual_budget_anomaly_card(test=False, db_path=test_db, post_to_discord=False)
    assert ok2 is True
    assert meta2["cards_staged"] == 0
    assert meta2["decision_staged"] is False
    assert len(meta2["anomalies"]) == 1
    assert "Electrician Express" in summary2


# ==============================================================================
# Workflow 5: Weather / Energy Pre-Adjustment Card Tests
# ==============================================================================
def test_weather_energy_silent_when_nominal(test_db: Path) -> None:
    """Nominal weather (rain < 0.25 in, temp 40-89F) produces 0 cards."""
    weather = {
        "rain_inches": 0.10,
        "temp_high": 74.0,
        "temp_low": 52.0,
    }
    ok, summary, meta = run_weather_energy_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        weather_override=weather,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0
    assert meta["triggers"] == []


def test_weather_energy_triggers_on_rain(test_db: Path) -> None:
    """Rain >= 0.25 in triggers weather pre-adjustment alert without staging a Decision Card."""
    weather = {"rain_inches": 0.45}
    ok, summary, meta = run_weather_energy_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        weather_override=weather,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert len(meta["triggers"]) == 1
    assert "Heavy Rain" in summary
    assert "0.45 in" in summary

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_weather_energy_triggers_on_heat(test_db: Path) -> None:
    """Heat >= 90F triggers pre-cooling energy alert without staging a Decision Card."""
    weather = {"temp_high": 95.0}
    ok, summary, meta = run_weather_energy_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        weather_override=weather,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert len(meta["triggers"]) == 1
    assert "Extreme Heat" in summary
    assert "95.0°F" in summary


def test_weather_energy_triggers_on_cold(test_db: Path) -> None:
    """Cold <= 38F triggers freeze protection alert without staging a Decision Card."""
    weather = {"temp_low": 34.0}
    ok, summary, meta = run_weather_energy_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        weather_override=weather,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert len(meta["triggers"]) == 1
    assert "Near-Freezing Cold" in summary
    assert "34.0°F" in summary


def test_weather_energy_stages_atomic_cards_for_multiple_triggers(
    test_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple weather triggers (rain + extreme heat) emit a single clean direct alert to #home-assistant."""
    weather = {"rain_inches": 0.45, "temp_high": 95.0}
    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(
        _pdc_module,
        "_post_channel_message_rest",
        lambda cid, txt: (posted.append((cid, txt)) or 556677),
    )

    ok, summary, meta = run_weather_energy_card(
        test=False,
        db_path=test_db,
        post_to_discord=True,
        weather_override=weather,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["discord_message_id"] == 556677
    assert len(meta["triggers"]) == 2
    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_HOME_ASSISTANT
    assert "Heavy Rain" in posted[0][1]
    assert "Extreme Heat" in posted[0][1]

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_weather_energy_dry_run(test_db: Path) -> None:
    weather = {"temp_high": 92.0}
    ok, summary, meta = run_weather_energy_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        weather_override=weather,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Extreme Heat" in summary


def test_weather_energy_live_fetcher_fallback_and_read(
    test_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies safe fallback when HA credentials or server are offline, and staging on trigger."""
    # 1. No credentials -> returns {}
    monkeypatch.setenv("SECRETS_FILE_PATH", str(tmp_path / "nonexistent_secrets.json"))
    monkeypatch.delenv("HA_BASE_URL", raising=False)
    monkeypatch.delenv("HA_ACCESS_TOKEN", raising=False)
    assert _fetch_live_weather_data() == {}

    # Calling run_weather_energy_card with test=False and no credentials stays silent
    ok, summary, meta = run_weather_energy_card(test=False, db_path=test_db, post_to_discord=False)
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0

    # 2. Mock HA responding with extreme heat alert
    # Note: Using RFC 5737 documentation address per no_hardcoded_topology rule
    monkeypatch.setenv("HA_BASE_URL", "http://198.51.100.1:8123")
    monkeypatch.setenv("HA_ACCESS_TOKEN", "mock-token-secret")
    assert _get_ha_credentials() == ("http://198.51.100.1:8123", "mock-token-secret")

    mock_ha_payload = {
        "entity_id": "weather.forecast_home",
        "state": "sunny",
        "attributes": {
            "temperature": 75.0,
            "forecast": [
                {
                    "datetime": "2026-10-31T12:00:00+00:00",
                    "condition": "sunny",
                    "temperature": 96.5,
                    "templow": 65.0,
                    "precipitation": 0.0,
                }
            ],
        },
    }

    class MockHTTPResponse:
        def __init__(self, data: dict[str, Any]):
            self.status = 200
            self._raw = json.dumps(data).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> MockHTTPResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    with patch("urllib.request.urlopen", return_value=MockHTTPResponse(mock_ha_payload)):
        fetched = _fetch_live_weather_data()
        assert fetched.get("temp_high") == 96.5
        assert fetched.get("temp_low") == 65.0

        ok2, summary2, meta2 = run_weather_energy_card(test=False, db_path=test_db, post_to_discord=False)
        assert ok2 is True
        assert meta2["cards_staged"] == 0
        assert meta2["decision_staged"] is False
        assert len(meta2["triggers"]) == 1
        assert "Extreme Heat" in summary2
        assert "96.5°F" in summary2

    # 3. Connection error / timeout in urlopen falls back to {} safely
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Connection refused")):
        assert _fetch_live_weather_data() == {}


# ==============================================================================
# Workflow 6: Mid-Week Staple & Voice Grocery Card Tests
# ==============================================================================
def test_midweek_grocery_silent_when_zero_items(test_db: Path) -> None:
    """When zero due staples or task items exist, card is strictly silent."""
    ok, summary, meta = run_midweek_grocery_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override={"due_staples": [], "task_items": []},
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_midweek_grocery_stages_card_with_staples_and_tasks(test_db: Path) -> None:
    """Aggregates due staples and pending tasks into a clean direct shopping alert without staging a card."""
    override = {
        "due_staples": [
            {"id": "milk", "name": "Organic Whole Milk", "days_elapsed": 7, "cadence_days": 7},
            {"id": "bread", "name": "Sourdough Bread", "days_elapsed": 8, "cadence_days": 7},
        ],
        "task_items": [
            {"summary": "Avocado oil spray"},
            {"summary": "Greek yogurt"},
        ],
    }

    ok, summary, meta = run_midweek_grocery_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override=override,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["due_staples_count"] == 2
    assert meta["task_items_count"] == 2
    assert meta["total_items"] == 4
    assert "Organic Whole Milk" in summary
    assert "Avocado oil spray" in summary
    assert "**Approve Action:**" not in summary

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


def test_midweek_grocery_dry_run(test_db: Path) -> None:
    override = {"due_staples": [{"name": "Bananas"}], "task_items": []}
    ok, summary, meta = run_midweek_grocery_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        items_override=override,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Bananas" in summary


def test_midweek_grocery_untruncated_full_list_and_afx_link(test_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Renders all >6 staples and task items without truncation, includes 1-click Whole Foods AFX cart link, and posts directly to #shopping."""
    staples = [
        {"id": f"staple-{i}", "name": f"Staple Item {i}", "days_elapsed": 10 + i, "cadence_days": 7, "default_amount": 2 if i == 3 else 1}
        for i in range(1, 16)
    ]
    tasks = [{"summary": f"Voice Task Item {j}"} for j in range(1, 10)]
    override = {"due_staples": staples, "task_items": tasks}

    posted: list[tuple[int, str]] = []
    monkeypatch.setattr(
        _pdc_module,
        "_post_channel_message_rest",
        lambda cid, txt: (posted.append((cid, txt)) or 1122334455),
    )

    ok, summary, meta = run_midweek_grocery_card(
        test=False,
        db_path=test_db,
        post_to_discord=True,
        items_override=override,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["decision_staged"] is False
    assert meta["due_staples_count"] == 15
    assert meta["task_items_count"] == 9
    assert meta["total_items"] == 24
    assert meta["discord_message_id"] == 1122334455
    assert len(posted) == 1
    assert posted[0][0] == CHANNEL_SHOPPING
    assert "more staples" not in posted[0][1]
    assert "**Approve Action:**" not in posted[0][1]
    assert "more staples" not in summary
    assert "more task items" not in summary
    for i in range(1, 16):
        assert f"Staple Item {i}" in summary
        assert f"Staple Item {i}" in posted[0][1]
    for j in range(1, 10):
        assert f"Voice Task Item {j}" in summary
        assert f"Voice Task Item {j}" in posted[0][1]
    assert "2x `Staple Item 3`" in summary
    assert "1-Click Whole Foods Cart" in summary
    assert "https://www.amazon.com/afx/ingredients/landingencoded" in summary
    assert meta.get("afx_url", "").startswith("https://www.amazon.com/afx/ingredients/landingencoded")

    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


# ==============================================================================
# Workflow 7: Evening PM Hobby Build Card Tests
# ==============================================================================
def test_evening_pm_build_silent_when_no_candidate(test_db: Path) -> None:
    """When no backlog candidate is available, evening PM build is silent."""
    ok, summary, meta = run_evening_pm_build_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        candidate_override=None,
    )
    assert ok is True
    assert summary == ""
    assert meta["cards_staged"] == 0


def test_evening_pm_build_stages_card_and_writes_plan(test_db: Path, isolate_forge_plans_dir: Path) -> None:
    """Writes valid ForgePlan JSON to forge_plans/ and stages forge_enqueue Decision Card in #projects."""
    candidate = {
        "title": "Wire PM Hobby Decision Engine",
        "objective": "Build automated PM hobby build dispatcher with test suite",
        "repo": str(_WORKSPACE_DIR),
        "target_files": ["tools/proactive_decision_cards.py"],
        "instructions": "Implement evening PM hobby build card and verify with pytest.",
    }

    ok, summary, meta = run_evening_pm_build_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        candidate_override=candidate,
    )
    assert ok is True
    assert meta["cards_staged"] == 1
    assert "Wire PM Hobby Decision Engine" in summary

    # Verify plan file on disk
    plan_file = Path(meta["plan_file"])
    assert plan_file.exists()
    plan_data = json.loads(plan_file.read_text(encoding="utf-8"))
    assert plan_data["title"] == "Wire PM Hobby Decision Engine"
    assert plan_data["origin_channel_id"] == str(CHANNEL_PROJECTS)
    assert len(plan_data["chunks"]) == 1

    # Verify staged in SQLite
    conn = sqlite3.connect(test_db)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (meta["decision_id"],)).fetchone()
    conn.close()

    assert row is not None
    assert row["category"] == "forge"
    assert row["channel_id"] == CHANNEL_PROJECTS
    assert row["handler_type"] == "forge_enqueue"
    assert "**Approve Action:**" in row["summary"]

    payload = json.loads(row["payload_json"])
    assert payload["plan_file"] == str(plan_file)
    assert payload["chunk_count"] == 1


def test_evening_pm_build_dry_run(test_db: Path, isolate_forge_plans_dir: Path) -> None:
    candidate = {
        "title": "Hobby Experiment",
        "repo": str(_WORKSPACE_DIR),
    }
    ok, summary, meta = run_evening_pm_build_card(
        dry_run=True,
        test=True,
        db_path=test_db,
        candidate_override=candidate,
    )
    assert ok is True
    assert meta["cards_staged"] == 0
    assert meta["dry_run"] is True
    assert "Hobby Experiment" in summary

    # Verify no file written and no DB row created
    assert len(list(isolate_forge_plans_dir.iterdir())) == 0
    conn = sqlite3.connect(test_db)
    count = conn.execute("SELECT COUNT(*) FROM forge_decisions").fetchone()[0]
    conn.close()
    assert count == 0


# ==============================================================================
# CLI Entrypoint Tests
# ==============================================================================
def test_cli_entrypoint_all_test_mode(test_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verifies that running CLI with --test and --workflow all completes cleanly for all 7 workflows."""
    with (
        patch("tools.proactive_decision_cards.FORGE_DB_PATH", test_db),
        patch.object(sys, "argv", ["proactive_decision_cards.py", "--test", "--workflow", "all"]),
    ):
        main()
    captured = capsys.readouterr()
    assert "[TRIAGE] OK" in captured.out
    assert "[CALENDAR] OK" in captured.out
    assert "[DINNER] OK" in captured.out
    assert "[BUDGET] OK" in captured.out
    assert "[WEATHER] OK" in captured.out
    assert "[GROCERY] OK" in captured.out
    assert "[PM_BUILD] OK" in captured.out


def test_cli_entrypoint_single_workflow_dry_run(test_db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Verifies that running CLI with --dry-run and a single workflow completes cleanly."""
    with (
        patch("tools.proactive_decision_cards.FORGE_DB_PATH", test_db),
        patch.object(sys, "argv", ["proactive_decision_cards.py", "--dry-run", "--workflow", "budget"]),
    ):
        main()
    captured = capsys.readouterr()
    assert "[BUDGET] OK" in captured.out


def test_staged_proactive_decision_cards_clean_format(
    test_db: Path, isolate_triage_seen: Path
) -> None:
    """Staged Decision Cards omit redundant ### headers and use concise Approve Action lines."""
    now_pt = datetime.now(PT)
    today = now_pt.date()

    # 1. Comms triage card
    run_inbox_rcs_action_triage_card(
        slot="morning",
        test=True,
        db_path=test_db,
        post_to_discord=False,
        items_override=[
            {
                "id": "school-clean-1",
                "source": "gmail",
                "sender": "director@preschool.org",
                "subject": "Preschool early dismissal reminder",
            }
        ],
        stage=True,
    )

    # 2. Calendar radar card
    run_family_calendar_radar_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        events_override=[
            {
                "id": "ev-prep-clean",
                "summary": "Summer Camp Check-in",
                "start": (now_pt + timedelta(hours=10)).isoformat(),
                "end": (now_pt + timedelta(hours=12)).isoformat(),
            }
        ],
        stage=True,
    )

    # 3. Dinner pivot card
    run_dinner_pivot_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        plan_override={"name": "Homemade Lasagna", "total_time": 60},
        events_override=[
            {
                "summary": "Soccer Practice",
                "start": datetime(today.year, today.month, today.day, 16, 30, tzinfo=PT).isoformat(),
                "end": datetime(today.year, today.month, today.day, 17, 30, tzinfo=PT).isoformat(),
            },
            {
                "summary": "School Board Meeting",
                "start": datetime(today.year, today.month, today.day, 18, 0, tzinfo=PT).isoformat(),
                "end": datetime(today.year, today.month, today.day, 19, 30, tzinfo=PT).isoformat(),
            },
        ],
        stage=True,
    )

    # 4. Budget anomaly card
    run_actual_budget_anomaly_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        anomalies_override=[
            {
                "type": "uncategorized_merchant",
                "merchant": "Pacific Hardware Supply",
                "amount": 78.45,
                "account": "Chase Checking",
            }
        ],
        stage=True,
    )

    # 5. Weather / energy card
    run_weather_energy_card(
        test=True,
        db_path=test_db,
        post_to_discord=False,
        weather_override={"rain_inches": 0.45},
        stage=True,
    )

    conn = sqlite3.connect(test_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT category, summary FROM forge_decisions ORDER BY rowid").fetchall()
    conn.close()

    by_category = {r["category"]: r["summary"] for r in rows}
    assert set(by_category) == {"comms", "calendar", "mealie", "finances", "home_assistant"}

    for cat, summary in by_category.items():
        assert "### " not in summary, f"Redundant ### header in {cat}: {summary}"
        assert "Create task in task manager:" not in summary, f"Verbose Approve Action in {cat}: {summary}"

    assert "**Approve Action:** Add follow-up task for director@preschool.org." in by_category["comms"]
    assert "**Approve Action:** Add calendar task." in by_category["calendar"]
    assert "**Approve Action:** Add dinner pivot task." in by_category["mealie"]
    assert "**Approve Action:** Add budget review task." in by_category["finances"]
    assert "**Approve Action:** Add weather/energy alert task." in by_category["home_assistant"]
