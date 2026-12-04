"""Unit tests for BRIEF Wave 2 task handoff validator and staleness backoff engine."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.config import BriefConfig
from tools.brief.queue import BriefQueue
from tools.brief.tasks import (
    _TASK_SLUG_RE,
    create_or_update_task_handoff,
    evaluate_task_staleness,
    mark_tasks_nudged,
    parse_task_file,
    render_task_file,
    resolve_task_path,
    scan_dated_reminders,
    scan_personal_tasks,
    scan_tasks_for_daily_review,
    scan_upcoming_birthdays,
    scan_upcoming_renewals,
    validate_task_slug,
)
from tools.brief.tasks import (
    main as tasks_cli_main,
)
from tools.brief.timer_runner import (
    dated_reminders_state_path,
    enqueue_dated_reminders,
    enqueue_weekly_proactive_digest,
    load_dated_reminders_state,
)

PT = ZoneInfo("America/Los_Angeles")


def _pt_epoch(year: int, month: int, day: int, hour: int = 9, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, 0, tzinfo=PT).timestamp()


def test_slug_validation_and_path_traversal_rejection(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir(parents=True)

    valid_slug = "20261124-follow-up-dentist"
    assert _TASK_SLUG_RE.fullmatch(valid_slug) is not None
    assert validate_task_slug(valid_slug) == valid_slug
    slug, path = resolve_task_path(task_dir, valid_slug)
    assert slug == valid_slug
    assert path == (task_dir / f"{valid_slug}.md").resolve()

    bad_slugs = [
        "",
        "   ",
        "follow-up-without-date",
        "2026112-short-date",
        "20261124-a",  # too short after date prefix (requires at least 2 chars)
        "20261124-Upper-Case",
        "20261124-under_score",
        "20261124--leading-dash",
        "../20261124-escape",
        "20261124-nested/slug",
        "20261124-nested\\slug",
        "..\\20261124-escape",
        "20261124-with.dot",
        f"20261124-{'a' * 64}",  # exceeds 63-char slug tail
    ]
    for bad in bad_slugs:
        with pytest.raises(ValueError):
            validate_task_slug(bad)
        with pytest.raises(ValueError):
            create_or_update_task_handoff(task_dir, bad, summary="should fail")


def test_handoff_rejects_invalid_status_and_timestamp(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    slug = "20261124-valid-slug"

    with pytest.raises(ValueError, match="Invalid task status"):
        create_or_update_task_handoff(task_dir, slug, status="pending")

    with pytest.raises(ValueError, match="Invalid ISO-8601 timestamp"):
        create_or_update_task_handoff(
            task_dir,
            slug,
            status="open",
            next_check="not-a-timestamp",
        )


def test_atomic_create_and_update_preserves_gate_receipts_entities_and_body(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "task"
    slug = "20261124-vendor-contract"
    t0 = _pt_epoch(2026, 11, 24, 10, 30)

    created = create_or_update_task_handoff(
        task_dir,
        slug,
        status="open",
        entities=["thread:abc123", "person:Alex"],
        summary="Initial intake handoff from email thread.",
        source_session="intake/gmail/abc123",
        now=t0,
    )
    assert created["created"] is True
    assert created["status"] == "open"
    assert created["waiting_on"] == ""
    # Default +3d for open task
    assert created["next_check"] == "2026-11-27T10:30:00-08:00"
    assert created["entities"] == ["thread:abc123", "person:Alex"]
    assert created["gate_receipts"] == []
    assert created["nudge_count"] == 0
    assert created["last_nudged_at"] == ""
    assert "2026-11-24 10:30 PT" in created["body"]
    assert "Initial intake handoff from email thread." in created["body"]

    # Simulate task session recording a gate receipt directly in the file
    task_path = task_dir / f"{slug}.md"
    parsed = parse_task_file(task_path)
    fm = dict(parsed["frontmatter"])
    fm["gate_receipts"] = ["gate-receipt:prop-01:approved (event_id=cal_99)"]
    task_path.write_text(render_task_file(fm, parsed["body"]), encoding="utf-8")

    # Update existing task to blocked status without explicit next_check -> defaults to +6d
    t1 = _pt_epoch(2026, 11, 25, 14, 15)
    updated = create_or_update_task_handoff(
        task_dir,
        slug,
        status="blocked",
        waiting_on="Vendor counter-signature",
        entities=["doc:contract-v2", "thread:abc123"],
        summary="Sent calendar invite; waiting on signed PDF.",
        source_session="task/20261124-vendor-contract",
        now=t1,
    )
    assert updated["created"] is False
    assert updated["status"] == "blocked"
    assert updated["waiting_on"] == "Vendor counter-signature"
    assert updated["next_check"] == "2026-12-01T14:15:00-08:00"
    assert updated["gate_receipts"] == ["gate-receipt:prop-01:approved (event_id=cal_99)"]
    assert updated["entities"] == ["thread:abc123", "person:Alex", "doc:contract-v2"]
    assert "Initial intake handoff from email thread." in updated["body"]
    assert "Sent calendar invite; waiting on signed PDF." in updated["body"]

    # No leftover .tmp files
    assert list(task_dir.glob(".*tmp*")) == []

    # Clean close clears waiting_on and next_check while keeping receipts & history
    t2 = _pt_epoch(2026, 11, 26, 16, 0)
    closed = create_or_update_task_handoff(
        task_dir,
        slug,
        status="done",
        summary="Contract countersigned and archived.",
        now=t2,
    )
    assert closed["status"] == "done"
    assert closed["waiting_on"] == ""
    assert closed["next_check"] == ""
    assert closed["gate_receipts"] == ["gate-receipt:prop-01:approved (event_id=cal_99)"]


def test_staleness_thresholds_3d_open_vs_6d_blocked() -> None:
    t0 = _pt_epoch(2026, 11, 1, 9, 0)
    future_check = "2026-11-20T09:00:00-08:00"

    open_task = {
        "status": "open",
        "waiting_on": "",
        "next_check": future_check,
        "nudge_count": 0,
        "last_nudged_at": "",
    }
    blocked_task = {
        "status": "blocked",
        "waiting_on": "External reply",
        "next_check": future_check,
        "nudge_count": 0,
        "last_nudged_at": "",
    }

    # At +2.5 days: neither open nor blocked is stale
    t_2_5d = t0 + 2.5 * 86400
    res_open_early = evaluate_task_staleness(open_task, mtime=t0, now=t_2_5d)
    assert res_open_early["is_stale"] is False
    assert res_open_early["should_surface"] is False
    assert res_open_early["next_backoff_days"] == 3

    # At +3.0 days: open is stale (3d threshold), blocked is NOT stale (6d threshold)
    t_3d = t0 + 3.0 * 86400
    res_open_3d = evaluate_task_staleness(open_task, mtime=t0, now=t_3d)
    assert res_open_3d["is_stale"] is True
    assert res_open_3d["should_surface"] is True
    assert res_open_3d["next_backoff_days"] == 3

    res_blocked_3d = evaluate_task_staleness(blocked_task, mtime=t0, now=t_3d)
    assert res_blocked_3d["is_stale"] is False
    assert res_blocked_3d["should_surface"] is False
    assert res_blocked_3d["next_backoff_days"] == 6

    # At +5.9 days: blocked still not stale
    t_5_9d = t0 + 5.9 * 86400
    assert evaluate_task_staleness(blocked_task, mtime=t0, now=t_5_9d)["is_stale"] is False

    # At +6.0 days: blocked becomes stale
    t_6d = t0 + 6.0 * 86400
    res_blocked_6d = evaluate_task_staleness(blocked_task, mtime=t0, now=t_6d)
    assert res_blocked_6d["is_stale"] is True
    assert res_blocked_6d["should_surface"] is True
    assert res_blocked_6d["next_backoff_days"] == 6


def test_day_3_7_14_backoff_suppression_prevents_daily_nagging(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    slug = "20261101-reimburse-receipt"
    t0 = _pt_epoch(2026, 11, 1, 9, 0)

    # Create open task at Day 0 (default next_check = Day 3)
    create_or_update_task_handoff(
        task_dir,
        slug,
        status="open",
        summary="Submit travel receipt.",
        now=t0,
    )

    # Day 3: task is due and stale (nudge_count=0 -> threshold 3d)
    day3 = t0 + 3 * 86400
    scan_day3 = scan_tasks_for_daily_review(task_dir, now=day3)
    assert scan_day3["has_actionable_items"] is True
    assert len(scan_day3["stale_tasks"]) == 1
    assert scan_day3["stale_tasks"][0]["next_backoff_days"] == 3

    # Mark nudged on Day 3 -> nudge_count=1, last_nudged_at=Day 3
    nudged1 = mark_tasks_nudged(task_dir, [slug], now=day3)
    assert len(nudged1) == 1
    assert nudged1[0]["nudge_count"] == 1

    # Days 4 through 9 (1d to 6d after nudge 1): suppressed by 7d backoff window
    for offset_days in (4, 5, 8, 9):
        scan_mid = scan_tasks_for_daily_review(task_dir, now=t0 + offset_days * 86400)
        assert scan_mid["has_actionable_items"] is False
        assert scan_mid["due_tasks"] == []
        assert scan_mid["stale_tasks"] == []

    # Day 10 (7 days after Day 3 nudge): surfaces again (nudge_count=1 -> threshold 7d)
    day10 = day3 + 7 * 86400
    scan_day10 = scan_tasks_for_daily_review(task_dir, now=day10)
    assert scan_day10["has_actionable_items"] is True
    assert len(scan_day10["stale_tasks"]) == 1
    assert scan_day10["stale_tasks"][0]["next_backoff_days"] == 7

    # Mark nudged on Day 10 -> nudge_count=2, last_nudged_at=Day 10
    nudged2 = mark_tasks_nudged(task_dir, [slug], now=day10)
    assert nudged2[0]["nudge_count"] == 2

    # Day 17 (7 days after nudge 2): still suppressed by 14d backoff window
    day17 = day10 + 7 * 86400
    scan_day17 = scan_tasks_for_daily_review(task_dir, now=day17)
    assert scan_day17["has_actionable_items"] is False

    # Day 24 (14 days after nudge 2): surfaces at 14d cap
    day24 = day10 + 14 * 86400
    scan_day24 = scan_tasks_for_daily_review(task_dir, now=day24)
    assert scan_day24["has_actionable_items"] is True
    assert scan_day24["stale_tasks"][0]["next_backoff_days"] == 14


def test_clean_close_done_canceled_ignored_and_empty_dir_silent_scan(
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "empty_task"
    empty_scan = scan_tasks_for_daily_review(empty_dir, now=_pt_epoch(2026, 11, 24, 9, 0))
    assert empty_scan == {
        "open_count": 0,
        "blocked_count": 0,
        "due_tasks": [],
        "stale_tasks": [],
        "actionable_tasks": [],
        "has_actionable_items": False,
    }

    task_dir = tmp_path / "task"
    t0 = _pt_epoch(2026, 11, 1, 9, 0)
    create_or_update_task_handoff(
        task_dir,
        "20261101-done-task",
        status="done",
        summary="Completed task.",
        now=t0,
    )
    create_or_update_task_handoff(
        task_dir,
        "20261101-canceled-task",
        status="canceled",
        summary="Canceled task.",
        now=t0,
    )

    # Even 30 days later, done/canceled tasks never count as open/blocked or surface
    t_later = t0 + 30 * 86400
    scan = scan_tasks_for_daily_review(task_dir, now=t_later)
    assert scan["open_count"] == 0
    assert scan["blocked_count"] == 0
    assert scan["has_actionable_items"] is False
    assert scan["due_tasks"] == []
    assert scan["stale_tasks"] == []


def test_cli_handoff_and_scan_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = tmp_path / "task"
    rc1 = tasks_cli_main(
        [
            "handoff",
            "--task-dir",
            str(task_dir),
            "--slug",
            "20261124-cli-check",
            "--status",
            "open",
            "--next-check",
            "2020-01-01T09:00:00-08:00",
            "--entity",
            "thread:t1,person:Bob",
            "--summary",
            "Created via CLI",
        ]
    )
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["slug"] == "20261124-cli-check"
    assert out1["entities"] == ["thread:t1", "person:Bob"]

    rc2 = tasks_cli_main(
        [
            "scan",
            "--task-dir",
            str(task_dir),
            "--mark-nudged",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["has_actionable_items"] is True
    assert len(out2["due_tasks"]) == 1

    # Verify --mark-nudged incremented nudge_count on disk
    parsed = parse_task_file(task_dir / "20261124-cli-check.md")
    assert parsed["nudge_count"] == 1
    assert parsed["last_nudged_at"] != ""


def test_scan_personal_tasks_filters_and_classifies(tmp_path: Path) -> None:
    now_ts = _pt_epoch(2026, 11, 26, 7, 0)

    # Missing or invalid file returns empty scan cleanly
    missing_scan = scan_personal_tasks(tmp_path / "missing.json", now=now_ts)
    assert missing_scan["open_personal_count"] == 0
    assert missing_scan["actionable_personal_tasks"] == []
    assert missing_scan["has_actionable_personal"] is False

    tasks_json = tmp_path / "tasks.json"
    tasks_json.write_text(
        json.dumps(
            [
                {"id": 1, "title": "Completed chore", "priority": "p1", "status": "completed"},
                {"id": 2, "title": "Retired chore", "priority": "p2", "status": "retired"},
                {"id": 3, "title": "Canceled chore", "priority": "p2", "status": "canceled"},
                {"id": 4, "title": "fix(brief): dev ticket", "priority": "p1", "status": "pending"},
                {"id": 5, "title": "Internal flagged", "priority": "p1", "status": "pending", "dev": True},
                {
                    "id": 114,
                    "title": "Replace front yard irrigation controller",
                    "priority": "p2",
                    "status": "pending",
                    "due": "2026-11-16",
                },
                {
                    "id": 116,
                    "title": "Enable HA Companion App BLE Transmitter",
                    "priority": "p2",
                    "status": "pending",
                    "due": "2026-11-26T00:00:00.000Z",
                    "target_time_pt": "Thu Nov 26 @ 10:00 AM PT",
                },
                {
                    "id": 117,
                    "title": "Urgent school form",
                    "priority": "p1",
                    "status": "pending",
                    "due": "2026-11-26",
                },
                {
                    "id": 48,
                    "title": "Rewire the BAF fans",
                    "priority": "p1",
                    "status": "pending",
                },
                {
                    "id": 115,
                    "title": "Evaluate Nest 4th-Gen Matter update",
                    "priority": "p2",
                    "status": "pending",
                    "due": "2026-12-15",
                },
                {
                    "id": 30,
                    "title": "Setup living room motion detector",
                    "priority": "p2",
                    "status": "pending",
                },
            ]
        ),
        encoding="utf-8",
    )

    res = scan_personal_tasks(tasks_json, now=now_ts)
    assert res["open_personal_count"] == 6
    assert [t["id"] for t in res["overdue"]] == [114]
    assert [t["id"] for t in res["due_today"]] == [117, 116]
    assert [t["id"] for t in res["high_priority"]] == [117, 48]
    assert [t["id"] for t in res["upcoming"]] == [115]
    assert [t["id"] for t in res["backlog"]] == [30]
    # Deduplicated actionable tasks: overdue (114) -> due_today (117, 116) -> remaining p1 (48)
    assert [t["id"] for t in res["actionable_personal_tasks"]] == [114, 117, 116, 48]
    assert len(res["all_open_personal_tasks"]) == 6
    assert res["has_actionable_personal"] is True


def test_scan_tasks_for_daily_review_merges_personal_tasks_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    task_dir = tmp_path / "task"
    tasks_json = tmp_path / "tasks.json"
    tasks_json.write_text(
        json.dumps(
            [
                {
                    "id": 116,
                    "title": "Enable HA Companion App BLE Transmitter",
                    "priority": "p2",
                    "status": "pending",
                    "due": "2026-11-26",
                },
                {
                    "id": 48,
                    "title": "Rewire the BAF fans",
                    "priority": "p1",
                    "status": "pending",
                },
            ]
        ),
        encoding="utf-8",
    )

    # Works even when task_dir does not exist yet
    now_ts = _pt_epoch(2026, 11, 26, 7, 0)
    merged = scan_tasks_for_daily_review(
        task_dir,
        now=now_ts,
        personal_tasks_path=tasks_json,
    )
    assert merged["open_count"] == 2
    assert merged["open_personal_count"] == 2
    assert merged["has_actionable_items"] is True
    assert len(merged["due_tasks"]) == 1
    assert len(merged["actionable_tasks"]) == 2
    assert merged["personal_tasks"]["open_personal_count"] == 2

    # CLI scan with --personal-tasks-path and --mark-nudged handles personal tasks cleanly
    create_or_update_task_handoff(
        task_dir,
        "20261124-follow-up-item",
        status="open",
        next_check="2020-01-01T09:00:00-08:00",
        summary="MD task due",
    )
    rc = tasks_cli_main(
        [
            "scan",
            "--task-dir",
            str(task_dir),
            "--personal-tasks-path",
            str(tasks_json),
            "--mark-nudged",
        ]
    )
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["has_actionable_items"] is True
    assert cli_out["open_personal_count"] == 2
    assert len(cli_out["actionable_tasks"]) == 3
    assert parse_task_file(task_dir / "20261124-follow-up-item.md")["nudge_count"] == 1


def test_scan_dated_reminders_renewals_and_birthdays(tmp_path: Path) -> None:
    now_ts = _pt_epoch(2026, 12, 15, 9, 0)

    assert scan_dated_reminders(None, now=now_ts) == []
    assert scan_dated_reminders(tmp_path / "missing.json", now=now_ts) == []
    assert scan_upcoming_renewals(tmp_path / "missing.json", now=now_ts) == []
    assert scan_upcoming_birthdays(now=now_ts) == []

    reminders_path = tmp_path / "reminders.json"
    reminders_path.write_text(
        json.dumps(
            [
                {"id": "past-due", "due": "2026-12-10", "message": "Inspect furnace filter"},
                {"id": "due-today", "due": "2026-12-15", "message": "Renew domain registration"},
                {"id": "already-fired", "due": "2026-12-01", "message": "Old item"},
                {"id": "closed-item", "due": "2026-12-15", "message": "Done item", "status": "completed"},
                {"id": "renewal-10d", "due": "2026-12-25", "message": "Cloud backup subscription renewal"},
                {"id": "renewal-dup", "due": "2026-12-26", "message": "Cloud backup subscription renewal"},
                {"id": "renewal-30d", "due": "2027-01-14", "message": "Annual club membership renewal"},
                {"id": "beyond-30d", "due": "2027-01-20", "message": "Far future renewal"},
            ]
        ),
        encoding="utf-8",
    )

    due = scan_dated_reminders(reminders_path, now=now_ts, fired_ids={"already-fired"})
    assert [r["id"] for r in due] == ["past-due", "due-today"]

    renewals = scan_upcoming_renewals(reminders_path, now=now_ts, days=30)
    assert [r["id"] for r in renewals] == ["due-today", "renewal-10d", "renewal-30d"]

    contacts_csv = tmp_path / "birthdays.csv"
    contacts_csv.write_text(
        "Name,Birthday\n"
        "Alice Example,--12-20\n"
        "Bob Example,1988-01-05\n"
        "Leap Example,1992-02-29\n"
        "Skip Example,Expected in spring\n",
        encoding="utf-8",
    )
    friends_csv = tmp_path / "friends.csv"
    friends_csv.write_text(
        "Name,Birthday,Notes & Connections\n"
        "Alice Example,12-20,Partner: Pat\n"
        "Carol Example,01-10,Child Sam (12-28)\n",
        encoding="utf-8",
    )

    bdays = scan_upcoming_birthdays(
        birthdays_csv_path=contacts_csv,
        friends_csv_path=friends_csv,
        now=now_ts,
        days=30,
    )
    assert [(b["date"], b["label"]) for b in bdays] == [
        ("2026-12-20", "Alice Example's Birthday"),
        ("2026-12-28", "Sam's Birthday (Carol Example's family)"),
        ("2027-01-05", "Bob Example's Birthday"),
        ("2027-01-10", "Carol Example's Birthday"),
    ]


def test_enqueue_dated_reminders_state_and_idempotency(tmp_path: Path) -> None:
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    # 1. Missing reminders_path degrades cleanly.
    day1_ts = _pt_epoch(2026, 12, 3, 9, 0)
    assert enqueue_dated_reminders(queue, now=day1_ts, config=cfg) is None

    reminders_path = tmp_path / "reminders.json"
    reminders_payload = [
        {"id": "legacy-done", "due": "2026-11-01", "message": "Already fired in legacy"},
        {"id": "rem-day1", "due": "2026-12-03", "message": "Check water filter"},
        {"id": "rem-day2", "due": "2026-12-04", "message": "Call service provider"},
    ]
    reminders_text = json.dumps(reminders_payload)
    reminders_path.write_text(reminders_text, encoding="utf-8")

    # Seeded legacy fired file is respected read-only and never mutated.
    legacy_fired = tmp_path / "dated_reminders_fired.json"
    legacy_fired.write_text(json.dumps(["legacy-done"]), encoding="utf-8")

    ev1 = enqueue_dated_reminders(
        queue,
        now=day1_ts,
        reminders_path=reminders_path,
        config=cfg,
    )
    assert ev1 is not None

    with queue._tx() as conn:
        row1 = conn.execute(
            "SELECT source, key, target_tag, external_id, sender, body FROM events WHERE id = ?",
            (ev1,),
        ).fetchone()
    assert row1 is not None
    assert row1["source"] == "timer"
    assert row1["key"] == "dated-reminders"
    assert row1["target_tag"] == "timer/dated-reminders"
    assert row1["external_id"] == "dated-reminders-2026-12-03"
    assert row1["sender"] == "brief-timer"
    body1 = json.loads(row1["body"])
    assert body1["type"] == "dated_reminders"
    assert body1["count"] == 1
    assert [r["id"] for r in body1["reminders"]] == ["rem-day1"]

    # Source files were never mutated.
    assert reminders_path.read_text(encoding="utf-8") == reminders_text
    assert json.loads(legacy_fired.read_text(encoding="utf-8")) == ["legacy-done"]

    state = load_dated_reminders_state(cfg.state_dir, reminders_path=reminders_path)
    assert dated_reminders_state_path(cfg.state_dir).is_file()
    assert set(state["fired_ids"]) == {"legacy-done", "rem-day1"}

    # Same-day repeat is skipped / deduplicated.
    assert (
        enqueue_dated_reminders(
            queue,
            now=_pt_epoch(2026, 12, 3, 12, 0),
            reminders_path=reminders_path,
            config=cfg,
        )
        is None
    )

    # Next day fires only newly due rem-day2, not rem-day1.
    day2_ts = _pt_epoch(2026, 12, 4, 9, 0)
    ev2 = enqueue_dated_reminders(
        queue,
        now=day2_ts,
        reminders_path=reminders_path,
        config=cfg,
    )
    assert ev2 is not None
    with queue._tx() as conn:
        body2 = json.loads(
            conn.execute("SELECT body FROM events WHERE id = ?", (ev2,)).fetchone()["body"]
        )
    assert [r["id"] for r in body2["reminders"]] == ["rem-day2"]

    # Day 3 with nothing due returns None cleanly.
    assert (
        enqueue_dated_reminders(
            queue,
            now=_pt_epoch(2026, 12, 5, 9, 0),
            reminders_path=reminders_path,
            config=cfg,
        )
        is None
    )


def test_enqueue_weekly_proactive_digest_sources_and_degradation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.request
    from typing import Any

    from tools.brief.watchers import CALENDAR_API_BASE

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline weekly digest test must not call urlopen")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        readonly_token_path=tmp_path / "missing_ro.json",
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    sunday_ts = _pt_epoch(2026, 12, 6, 20, 0)

    # 1. All sources absent/empty -> returns None cleanly.
    assert enqueue_weekly_proactive_digest(queue, now=sunday_ts, config=cfg) is None

    # 2. Failing calendar client still degrades gracefully when renewals/birthdays exist.
    reminders_path = tmp_path / "reminders.json"
    reminders_path.write_text(
        json.dumps(
            [
                {"id": "ren-1", "due": "2026-12-20", "message": "Streaming subscription renewal"},
                {"id": "ren-late", "due": "2027-02-01", "message": "Too far ahead"},
            ]
        ),
        encoding="utf-8",
    )
    birthdays_csv = tmp_path / "birthdays.csv"
    birthdays_csv.write_text("Name,Birthday\nDana Example,12-12\n", encoding="utf-8")

    class _FailingCalClient:
        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del url, params
            raise RuntimeError("Calendar temporarily unavailable")

    ev_partial = enqueue_weekly_proactive_digest(
        queue,
        now=sunday_ts,
        config=cfg,
        calendar_client=_FailingCalClient(),
        reminders_path=reminders_path,
        birthdays_csv_path=birthdays_csv,
    )
    assert ev_partial is not None
    with queue._tx() as conn:
        row_p = conn.execute(
            "SELECT target_tag, external_id, body FROM events WHERE id = ?",
            (ev_partial,),
        ).fetchone()
    assert row_p is not None
    assert row_p["target_tag"] == "timer/weekly-proactive-digest"
    assert row_p["external_id"] == "weekly-proactive-digest-2026-W49"
    payload_p = json.loads(row_p["body"])
    assert payload_p["type"] == "weekly_proactive_digest"
    assert payload_p["week_id"] == "2026-W49"
    assert [r["id"] for r in payload_p["upcoming_renewals"]] == ["ren-1"]
    assert [b["label"] for b in payload_p["upcoming_birthdays_and_anniversaries"]] == [
        "Dana Example's Birthday"
    ]
    assert "calendar_lookahead" not in payload_p

    # 3. Same ISO week is idempotent.
    assert (
        enqueue_weekly_proactive_digest(
            queue,
            now=_pt_epoch(2026, 12, 6, 21, 30),
            config=cfg,
            reminders_path=reminders_path,
            birthdays_csv_path=birthdays_csv,
        )
        is None
    )

    # 4. Next Sunday combines 7-day calendar, 30-day renewals, CSV birthdays, and calendar anniversaries.
    class _FakeCalClient:
        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            assert url.startswith(CALENDAR_API_BASE)
            time_max = str((params or {}).get("timeMax") or "")
            items = [
                {
                    "id": "cal-week-1",
                    "summary": "Dentist Appointment",
                    "start": {"dateTime": "2026-12-15T10:00:00-08:00"},
                    "end": {"dateTime": "2026-12-15T11:00:00-08:00"},
                }
            ]
            # Day 22 anniversary only appears in 30-day horizon query.
            if "2027-01" in time_max:
                items.append(
                    {
                        "id": "cal-anniv-1",
                        "summary": "Wedding Anniversary",
                        "start": {"date": "2027-01-04"},
                        "end": {"date": "2027-01-05"},
                    }
                )
            return {"items": items}

    next_sunday_ts = _pt_epoch(2026, 12, 13, 20, 0)
    ev_full = enqueue_weekly_proactive_digest(
        queue,
        now=next_sunday_ts,
        config=cfg,
        calendar_client=_FakeCalClient(),
        reminders_path=reminders_path,
        birthdays_csv_path=birthdays_csv,
    )
    assert ev_full is not None
    with queue._tx() as conn:
        row_f = conn.execute("SELECT external_id, body FROM events WHERE id = ?", (ev_full,)).fetchone()
    assert row_f is not None
    assert row_f["external_id"] == "weekly-proactive-digest-2026-W50"
    payload_f = json.loads(row_f["body"])
    assert payload_f["calendar_lookahead"]["event_count"] == 1
    assert payload_f["calendar_lookahead"]["events"][0]["summary"] == "Dentist Appointment"
    assert [m["label"] for m in payload_f["upcoming_birthdays_and_anniversaries"]] == [
        "Wedding Anniversary"
    ]
