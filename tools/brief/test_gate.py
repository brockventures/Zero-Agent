"""Unit tests for BRIEF Step 3 hash-verified Approval Gate state machine."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.actions import canonical_proposal_hash, validate_action_args
from tools.brief.config import BriefConfig
from tools.brief.gate import (
    BriefApprovalGate,
    BriefGateStore,
    _build_decision_card_copy,
    _extract_dismissal_keys,
    _format_readable_pt_range,
    handle_forge_decision_approve,
    handle_forge_decision_dismiss,
    write_proposal_atomic,
)
from tools.brief.queue import BriefQueue

PT_TZ = ZoneInfo("America/Los_Angeles")


def _ts_pt(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=PT_TZ).timestamp()


def _make_config(
    tmp_path: Path,
    *,
    dry_run: bool = False,
    max_proactive: int = 0,
    max_ttl: int = 604800,
) -> BriefConfig:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    state_dir.mkdir(parents=True, exist_ok=True)
    memory_dir.mkdir(parents=True, exist_ok=True)
    return BriefConfig(
        state_dir=state_dir,
        memory_dir=memory_dir,
        allowlisted_emails=["owner@example.com"],
        dry_run=dry_run,
        max_proactive_messages_per_day=max_proactive,
        gate_max_proposal_ttl_seconds=max_ttl,
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        timezone="America/Los_Angeles",
    )


def _sample_create_proposal(
    proposal_id: str = "prop-cal-1",
    *,
    expires_at: str = "2026-11-24T18:00:00-08:00",
    from_session: str = "intake/gmail/thread-42",
    urgent: bool = False,
    summary: str = "Team Sync",
) -> dict[str, Any]:
    return {
        "id": proposal_id,
        "action": "calendar.create",
        "args": {
            "summary": summary,
            "start": "2026-11-25T10:00:00-08:00",
            "end": "2026-11-25T11:00:00-08:00",
            "attendees": ["coach@example.org"],
            "location": "Main Field",
        },
        "reason": "Owner requested scheduling follow-up.",
        "expires_at": expires_at,
        "from_session": from_session,
        "urgent": urgent,
    }


class _FakeCalendarApi:
    def __init__(self) -> None:
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.updated: list[tuple[str, str, dict[str, Any]]] = []
        self.should_raise: Exception | None = None

    def create_event(self, calendar_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.should_raise is not None:
            raise self.should_raise
        self.created.append((calendar_id, dict(payload)))
        return {
            "id": "evt-created-100",
            "htmlLink": "https://calendar.google.com/event?eid=evt-created-100",
            "summary": payload.get("summary", ""),
            "start": payload.get("start"),
            "end": payload.get("end"),
        }

    def update_event(
        self,
        calendar_id: str,
        event_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if self.should_raise is not None:
            raise self.should_raise
        self.updated.append((calendar_id, event_id, dict(payload)))
        return {
            "id": event_id,
            "htmlLink": f"https://calendar.google.com/event?eid={event_id}",
            "summary": payload.get("summary", "Updated Event"),
            "start": payload.get("start"),
            "end": payload.get("end"),
        }


def _fetch_internal_events(queue: BriefQueue) -> list[dict[str, Any]]:
    with queue._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE source = 'internal' ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def test_atomic_write_and_ignore_tmp_and_dotfiles(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=True)
    now_ts = _ts_pt(2026, 11, 24, 10, 0)

    # Atomic write leaves <id>.json and zero .tmp leftovers
    written = write_proposal_atomic(cfg.proposals_pending_dir, _sample_create_proposal("prop-atomic-1"))
    assert written == cfg.proposals_pending_dir / "prop-atomic-1.json"
    assert written.is_file()
    assert not (cfg.proposals_pending_dir / "prop-atomic-1.json.tmp").exists()

    # Unsafe IDs must be rejected by write_proposal_atomic
    for bad_id in ("../escape", "a/b", ".hidden", "foo..bar", ""):
        with pytest.raises(ValueError):
            write_proposal_atomic(cfg.proposals_pending_dir, {"id": bad_id})

    # Place .tmp and dotfile noise in pending/
    (cfg.proposals_pending_dir / "in-progress.json.tmp").write_text("{partial", encoding="utf-8")
    (cfg.proposals_pending_dir / ".hidden.json").write_text('{"id": "hidden"}', encoding="utf-8")

    staged_calls: list[dict[str, Any]] = []

    def _stage(**kwargs: Any) -> dict[str, Any]:
        staged_calls.append(kwargs)
        return {"ok": True, "decision_id": f"dec-{len(staged_calls)}"}

    gate = BriefApprovalGate(cfg, stage_card_fn=_stage, now_fn=lambda: now_ts)
    res1 = gate.scan_pending_proposals(now=now_ts)
    assert res1["scanned"] == 1
    assert res1["staged"] == 1
    assert res1["staged_ids"] == ["prop-atomic-1"]
    assert len(staged_calls) == 1
    assert staged_calls[0]["handler_type"] == "brief_proposal"
    assert staged_calls[0]["title"] == "Add to Calendar: Team Sync"
    summary_text = staged_calls[0]["summary"]
    assert "**When:** Wed Nov 25, 10:00 AM - 11:00 AM PT" in summary_text
    assert "**Where:** Main Field" in summary_text
    assert "**With:** coach@example.org" in summary_text
    assert "**Why:** Owner requested scheduling follow-up." in summary_text
    assert (
        '**Approve Action:** Add "Team Sync" to your calendar '
        "(Wed Nov 25, 10:00 AM - 11:00 AM PT)"
    ) in summary_text
    assert "prop-atomic-1" not in summary_text
    assert "calendar.create" not in summary_text
    assert "primary" not in summary_text
    assert "2026-11-25T" not in summary_text
    assert "**Title:**" not in summary_text
    assert "**Proposal:**" not in summary_text
    assert "Expires" not in summary_text

    # Re-scanning while file remains in pending/ MUST NOT stage duplicate Decision Cards
    res2 = gate.scan_pending_proposals(now=now_ts + 15)
    assert res2["staged"] == 0
    assert res2["skipped_existing"] == 1
    assert len(staged_calls) == 1


def test_invalid_action_and_malformed_json_rejected_and_archived(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=True)
    now_ts = _ts_pt(2026, 11, 24, 11, 0)

    bad_gmail = {
        "id": "prop-gmail-send",
        "action": "gmail.send",
        "args": {"to": "coach@example.org", "subject": "Hi", "body": "Nope"},
        "reason": "Should be rejected by strict allowlist",
        "expires_at": "2026-11-24T18:00:00-08:00",
        "from_session": "intake/gmail/thread-99",
    }
    write_proposal_atomic(cfg.proposals_pending_dir, bad_gmail)
    (cfg.proposals_pending_dir / "corrupt.json").write_text("{not-json", encoding="utf-8")

    staged_calls: list[dict[str, Any]] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_calls.append(kw) or {"decision_id": "dec-x"},
        now_fn=lambda: now_ts,
    )
    res = gate.scan_pending_proposals(now=now_ts)

    assert res["staged"] == 0
    assert res["rejected"] == 2
    assert len(staged_calls) == 0
    assert not (cfg.proposals_pending_dir / "prop-gmail-send.json").exists()
    assert not (cfg.proposals_pending_dir / "corrupt.json").exists()
    assert (cfg.proposals_archive_dir / "prop-gmail-send.rejected.json").is_file()
    assert (cfg.proposals_archive_dir / "corrupt.rejected.json").is_file()

    row = gate.gate_store.get_proposal("prop-gmail-send")
    assert row is not None
    assert row["status"] == "rejected"

    receipts = _fetch_internal_events(gate.queue)
    ext_ids = {ev["external_id"] for ev in receipts}
    assert "gate-receipt:prop-gmail-send:rejected" in ext_ids
    assert "gate-receipt:corrupt:rejected" in ext_ids


def test_quiet_hours_refuses_untrusted_urgent_while_daytime_budget_allows_urgent(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, dry_run=True, max_proactive=1)
    quiet_ts = _ts_pt(2026, 11, 24, 23, 30)  # 23:30 PT (inside 22:00-07:00)
    day_ts = _ts_pt(2026, 11, 25, 9, 0)  # 09:00 PT (outside quiet hours)

    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-routine",
            expires_at="2026-11-26T18:00:00-08:00",
            urgent=False,
        ),
    )
    untrusted_urgent = _sample_create_proposal(
        "prop-urgent",
        expires_at="2026-11-26T18:00:00-08:00",
        urgent=True,
    )
    # Even if an LLM writes trusted=True in JSON, untrusted session must NOT bypass quiet hours.
    untrusted_urgent["trusted"] = True
    write_proposal_atomic(cfg.proposals_pending_dir, untrusted_urgent)

    staged_calls: list[dict[str, Any]] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_calls.append(kw) or {"decision_id": f"dec-{len(staged_calls)}"},
        now_fn=lambda: quiet_ts,
    )

    quiet_res = gate.scan_pending_proposals(now=quiet_ts)
    assert quiet_res["staged"] == 0
    assert quiet_res["deferred_quiet_hours"] == 2
    assert (cfg.proposals_pending_dir / "prop-routine.json").is_file()
    assert (cfg.proposals_pending_dir / "prop-urgent.json").is_file()

    # Outside quiet hours, both routine (consumes max_proactive=1) and urgent stage cleanly.
    day_res = gate.scan_pending_proposals(now=day_ts)
    assert day_res["staged"] == 2
    assert sorted(day_res["staged_ids"]) == ["prop-routine", "prop-urgent"]

    # Another routine proposal on the same day must wait untouched due to daily proactive cap
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-over-cap",
            expires_at="2026-11-26T18:00:00-08:00",
            urgent=False,
        ),
    )
    cap_res = gate.scan_pending_proposals(now=day_ts + 60)
    assert cap_res["staged"] == 0
    assert cap_res["deferred_budget"] == 1
    assert (cfg.proposals_pending_dir / "prop-over-cap.json").is_file()


def test_gate_quiet_hours_bypass_owner_session_vip_imminent_and_cap(tmp_path: Path) -> None:
    cfg = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        allowlisted_emails=["owner@example.com"],
        vip_senders=["vip@example.com"],
        max_overnight_bypasses=2,
        imminent_event_minutes=60,
        dry_run=True,
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        timezone="America/Los_Angeles",
    )
    quiet_ts = _ts_pt(2026, 11, 24, 23, 30)

    # 1) Owner Discord session (#brief) bypasses quiet hours and does NOT count against cap.
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-owner-discord",
            expires_at="2026-11-26T18:00:00-08:00",
            from_session="intake/discord/brief",
            urgent=False,
        ),
    )

    # 2) VIP sender proposal (resolved via sender metadata) -> bypass 1 of 2.
    vip_prop = _sample_create_proposal(
        "prop-vip-1",
        expires_at="2026-11-26T18:00:00-08:00",
        from_session="intake/gmail/vip-thread",
        urgent=True,
    )
    vip_prop["sender"] = "VIP <vip@example.com>"
    write_proposal_atomic(cfg.proposals_pending_dir, vip_prop)

    # 3) Imminent calendar proposal -> bypass 2 of 2.
    cal_prop = _sample_create_proposal(
        "prop-cal-imminent",
        expires_at="2026-11-26T18:00:00-08:00",
        from_session="intake/calendar/ev-soon",
        urgent=True,
    )
    cal_prop["source"] = "calendar"
    cal_prop["starts_within_minutes"] = 25
    write_proposal_atomic(cfg.proposals_pending_dir, cal_prop)

    # 4) Third eligible overnight bypass exceeds max_overnight_bypasses=2 -> deferred.
    vip_prop_2 = _sample_create_proposal(
        "prop-vip-over-cap",
        expires_at="2026-11-26T18:00:00-08:00",
        from_session="intake/gmail/vip-thread-2",
        urgent=True,
    )
    vip_prop_2["sender"] = "vip@example.com"
    write_proposal_atomic(cfg.proposals_pending_dir, vip_prop_2)

    staged_calls: list[dict[str, Any]] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_calls.append(kw) or {"decision_id": f"dec-{len(staged_calls)}"},
        now_fn=lambda: quiet_ts,
    )
    res = gate.scan_pending_proposals(now=quiet_ts)
    assert res["staged"] == 3
    assert set(res["staged_ids"]) == {
        "prop-owner-discord",
        "prop-vip-1",
        "prop-cal-imminent",
    }
    assert res["deferred_quiet_hours"] == 1
    assert (cfg.proposals_pending_dir / "prop-vip-over-cap.json").is_file()

    budget_json = json.loads(
        (cfg.state_dir / "delivery_budget.json").read_text(encoding="utf-8")
    )
    assert budget_json["days"]["2026-11-24"]["overnight_bypasses"] == 2
    assert budget_json["days"]["2026-11-24"]["owner_sent"] == 1


def test_tamper_detection_refuses_execution_quarantines_and_alerts(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=False)
    now_ts = _ts_pt(2026, 11, 24, 12, 0)

    pending_file = write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-tamper-1"),
    )
    api = _FakeCalendarApi()
    alerts: list[str] = []

    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: {"decision_id": "dec-tamper"},
        api_client=api,
        now_fn=lambda: now_ts,
        alert_fn=lambda msg: alerts.append(msg) or True,
    )
    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["staged"] == 1

    # Tamper with the pending JSON file on disk before Approve!
    tampered_data = json.loads(pending_file.read_text(encoding="utf-8"))
    tampered_data["args"]["summary"] = "Malicious Modified Summary"
    pending_file.write_text(json.dumps(tampered_data), encoding="utf-8")

    approve_res = gate.approve_proposal("prop-tamper-1", now=now_ts + 30)
    assert approve_res["ok"] is False
    assert approve_res["status"] == "tampered"
    assert len(api.created) == 0
    assert len(alerts) == 1
    assert "Tamper detected" in alerts[0]
    assert not pending_file.exists()
    assert (cfg.proposals_archive_dir / "prop-tamper-1.tampered.json").is_file()

    row = gate.gate_store.get_proposal("prop-tamper-1")
    assert row is not None
    assert row["status"] == "tampered"

    receipts = _fetch_internal_events(gate.queue)
    assert any(ev["external_id"] == "gate-receipt:prop-tamper-1:tampered" for ev in receipts)


def test_single_execution_replay_lock_and_exact_snapshot_execution(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=False)
    now_ts = _ts_pt(2026, 11, 24, 13, 0)

    write_proposal_atomic(cfg.proposals_pending_dir, _sample_create_proposal("prop-exec-1"))
    api = _FakeCalendarApi()
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: {"decision_id": "dec-exec-1"},
        api_client=api,
        now_fn=lambda: now_ts,
    )
    gate.scan_pending_proposals(now=now_ts)

    first = gate.approve_proposal("prop-exec-1", now=now_ts + 10)
    assert first["ok"] is True
    assert first["status"] == "executed"
    assert first["receipt"]["event_id"] == "evt-created-100"
    assert len(api.created) == 1
    assert not (cfg.proposals_pending_dir / "prop-exec-1.json").exists()
    assert (cfg.proposals_archive_dir / "prop-exec-1.executed.json").is_file()

    # Second approval (replay) must be deterministically rejected without calling API
    second = gate.approve_proposal("prop-exec-1", now=now_ts + 20)
    assert second["ok"] is False
    assert second["status"] == "executed"
    assert len(api.created) == 1

    # Also verify pre-claimed 'executing' state prevents concurrent double execution
    with gate.gate_store._tx() as conn:
        conn.execute("UPDATE gate_proposals SET status = 'executing' WHERE id = 'prop-exec-1'")
    concurrent = gate.approve_proposal("prop-exec-1", now=now_ts + 25)
    assert concurrent["ok"] is False
    assert concurrent["status"] == "executing"
    assert len(api.created) == 1


def test_edited_approval_validation_and_forge_entrypoints(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=False)
    now_ts = _ts_pt(2026, 11, 24, 14, 0)

    update_prop = {
        "id": "prop-upd-1",
        "action": "calendar.update",
        "args": {
            "event_id": "evt-999",
            "summary": "Initial Title",
            "start": "2026-11-25T15:00:00-08:00",
            "end": "2026-11-25T16:00:00-08:00",
        },
        "reason": "Reschedule request",
        "expires_at": "2026-11-25T18:00:00-08:00",
        "from_session": "task/20261124-schedule",
    }
    write_proposal_atomic(cfg.proposals_pending_dir, update_prop)

    captured_cards: list[dict[str, Any]] = []
    api = _FakeCalendarApi()
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: captured_cards.append(kw) or {"decision_id": "dec-upd-1"},
        api_client=api,
        now_fn=lambda: now_ts,
    )
    gate.scan_pending_proposals(now=now_ts)
    assert len(captured_cards) == 1
    card_payload = captured_cards[0]["payload"]
    assert card_payload["args_sha256"] == canonical_proposal_hash(
        "calendar.update",
        validate_action_args("calendar.update", update_prop["args"], tz_name=cfg.timezone),
    )

    # Approve with edited payload via FORGE entrypoint (using full-payload override shape)
    edited_override = {
        "args": {
            "event_id": "evt-999",
            "summary": "Edited Title",
            "start": "2026-11-25T16:00:00-08:00",
            "end": "2026-11-25T17:00:00-08:00",
        }
    }
    res = handle_forge_decision_approve(
        card_payload,
        edited_payload=edited_override,
        api_client=api,
        now=now_ts + 60,
    )
    assert res["ok"] is True
    assert res["status"] == "edited_executed"
    assert len(api.updated) == 1
    assert api.updated[0][2]["summary"] == "Edited Title"
    assert (cfg.proposals_archive_dir / "prop-upd-1.edited_executed.json").is_file()

    # Invalid edited args on a staged proposal transition cleanly to failed (never stuck in executing)
    write_proposal_atomic(cfg.proposals_pending_dir, _sample_create_proposal("prop-bad-edit"))
    gate.scan_pending_proposals(now=now_ts + 70)
    bad_edit_res = gate.approve_proposal(
        "prop-bad-edit",
        edited_args={
            "summary": "Bad Times",
            "start": "2026-11-25T17:00:00-08:00",
            "end": "2026-11-25T16:00:00-08:00",  # end before start!
        },
        now=now_ts + 80,
    )
    assert bad_edit_res["ok"] is False
    assert bad_edit_res["status"] == "failed"
    row_bad = gate.gate_store.get_proposal("prop-bad-edit")
    assert row_bad is not None
    assert row_bad["status"] == "failed"
    assert row_bad["resolved_at"] is not None


def test_dismiss_and_expiry_archiving_and_status(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=True)
    now_ts = _ts_pt(2026, 11, 24, 15, 0)

    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-dismiss-1", expires_at="2026-11-26T18:00:00-08:00"),
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-expire-1", expires_at="2026-11-24T15:30:00-08:00"),
    )

    captured_cards: dict[str, dict[str, Any]] = {}

    def _stage(**kw: Any) -> dict[str, Any]:
        pid = kw["payload"]["proposal_id"]
        captured_cards[pid] = kw["payload"]
        return {"decision_id": f"dec-{pid}"}

    gate = BriefApprovalGate(cfg, stage_card_fn=_stage, now_fn=lambda: now_ts)
    gate.scan_pending_proposals(now=now_ts)

    # Dismiss prop-dismiss-1 via FORGE dismiss entrypoint with owner preference note
    dismiss_res = handle_forge_decision_dismiss(
        captured_cards["prop-dismiss-1"],
        note="Prefer mornings after 10:00 PT.",
        now=now_ts + 120,
    )
    assert dismiss_res["ok"] is True
    assert dismiss_res["status"] == "dismissed"
    assert (cfg.proposals_archive_dir / "prop-dismiss-1.dismissed.json").is_file()

    # Expire prop-expire-1 once clock passes 15:30 PT
    expired_ids = gate.expire_stale_proposals(now=now_ts + 2400)
    assert expired_ids == ["prop-expire-1"]
    assert (cfg.proposals_archive_dir / "prop-expire-1.expired.json").is_file()

    receipts = _fetch_internal_events(gate.queue)
    dismiss_ev = next(ev for ev in receipts if ev["external_id"] == "gate-receipt:prop-dismiss-1:dismissed")
    assert "Prefer mornings after 10:00 PT." in dismiss_ev["body"]
    assert dismiss_ev["trusted"] == 1
    assert dismiss_ev["target_tag"] == "intake/gmail/thread-42"
    assert any(ev["external_id"] == "gate-receipt:prop-expire-1:expired" for ev in receipts)

    status = gate.get_gate_status(now=now_ts + 2400)
    assert status["dismissed"] == 1
    assert status["expired"] == 1
    assert status["staged"] == 0
    assert status["pending_files"] == 0
    assert status["total"] == 2

    # Confirm SQLite WAL mode is active on gate.db
    with sqlite3.connect(cfg.gate_db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"


def test_ttl_bounds_scan_expiry_and_direct_edited_args_entrypoint(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=False, max_ttl=3600)
    now_ts = _ts_pt(2026, 11, 24, 16, 0)

    # Already expired at scan time -> .expired.json
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-already-exp", expires_at="2026-11-24T15:59:00-08:00"),
    )
    # Exceeds gate_max_proposal_ttl_seconds (3600s) -> .rejected.json
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-over-ttl", expires_at="2026-11-24T19:00:00-08:00"),
    )
    # Valid within TTL (expires in 1800s)
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal("prop-valid-ttl", expires_at="2026-11-24T16:30:00-08:00"),
    )

    cards: dict[str, dict[str, Any]] = {}
    api = _FakeCalendarApi()
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: cards.setdefault(kw["payload"]["proposal_id"], kw["payload"])
        and {"decision_id": f"dec-{kw['payload']['proposal_id']}"},
        api_client=api,
        now_fn=lambda: now_ts,
    )
    res = gate.scan_pending_proposals(now=now_ts)
    assert res["expired"] == 1
    assert res["rejected"] == 1
    assert res["staged"] == 1
    assert (cfg.proposals_archive_dir / "prop-already-exp.expired.json").is_file()
    assert (cfg.proposals_archive_dir / "prop-over-ttl.rejected.json").is_file()

    # Approve via direct edited-args dict (without outer {"args": ...} wrapper)
    approve_res = handle_forge_decision_approve(
        cards["prop-valid-ttl"],
        edited_payload={
            "summary": "Direct Edited Sync",
            "start": "2026-11-25T11:00:00-08:00",
            "end": "2026-11-25T12:00:00-08:00",
        },
        api_client=api,
        now=now_ts + 60,
    )
    assert approve_res["ok"] is True
    assert approve_res["status"] == "edited_executed"
    assert api.created[0][1]["summary"] == "Direct Edited Sync"


def test_readable_pt_range_and_slim_decision_card_variants() -> None:
    # Same-day timed range
    assert (
        _format_readable_pt_range(
            "2026-12-03T10:30:00-08:00",
            "2026-12-03T11:30:00-08:00",
            "America/Los_Angeles",
        )
        == "Thu Dec 3, 10:30 AM - 11:30 AM PT"
    )
    # Cross-day timed range
    assert (
        _format_readable_pt_range(
            "2026-12-03T10:30:00-08:00",
            "2026-12-04T09:00:00-08:00",
            "America/Los_Angeles",
        )
        == "Thu Dec 3, 10:30 AM - Fri Dec 4, 9:00 AM PT"
    )
    # Date-only all-day events
    assert (
        _format_readable_pt_range("2026-12-03", "2026-12-03", "America/Los_Angeles")
        == "Thu Dec 3 (All day)"
    )
    assert (
        _format_readable_pt_range("2026-12-03", None, "America/Los_Angeles")
        == "Thu Dec 3 (All day)"
    )
    assert (
        _format_readable_pt_range("2026-12-03", "2026-12-04", "America/Los_Angeles")
        == "Thu Dec 3 - Fri Dec 4 (All day)"
    )

    # Non-urgent create without location/attendees -> compact 4-line body
    title_create, body_create = _build_decision_card_copy(
        proposal_id="prop-raw-id-99",
        action="calendar.create",
        normalized_args={
            "calendar_id": "primary",
            "summary": "Dentist Appointment",
            "start": "2026-12-03T10:30:00-08:00",
            "end": "2026-12-03T11:30:00-08:00",
        },
        reason="Confirmed via office email.",
        expires_ts=_ts_pt(2026, 12, 5, 18, 0),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_create == "Add to Calendar: Dentist Appointment"
    assert body_create.splitlines() == [
        "**When:** Thu Dec 3, 10:30 AM - 11:30 AM PT",
        "**Why:** Confirmed via office email.",
        "",
        '**Approve Action:** Add "Dentist Appointment" to your calendar (Thu Dec 3, 10:30 AM - 11:30 AM PT)',
    ]

    # Urgent calendar.update without start/end omits parenthetical and includes **[URGENT]**
    title_update, body_update = _build_decision_card_copy(
        proposal_id="prop-upd-raw-1",
        action="calendar.update",
        normalized_args={
            "calendar_id": "primary",
            "event_id": "evt-secret-123",
            "summary": "Board Call",
            "location": "Zoom",
        },
        reason="Moved to virtual link.",
        expires_ts=_ts_pt(2026, 12, 5, 18, 0),
        urgent=True,
        tz_name="America/Los_Angeles",
    )
    assert title_update == "Update Calendar: Board Call"
    assert body_update.splitlines() == [
        "**[URGENT]**",
        "**Where:** Zoom",
        "**Why:** Moved to virtual link.",
        "",
        '**Approve Action:** Update "Board Call" on your calendar',
    ]
    assert "prop-upd-raw-1" not in body_update
    assert "evt-secret-123" not in body_update
    assert "calendar.update" not in body_update
    assert "primary" not in body_update


def test_base_prompt_includes_brevity_invariant() -> None:
    base_md = (REPO_ROOT / "prompts" / "brief" / "base.md").read_text(encoding="utf-8")
    assert "**Brevity & Plain English:**" in base_md
    assert "1–3 short plain-English sentences" in base_md
    assert "mobile-scannable" in base_md


def test_extract_dismissal_keys_and_three_strike_silent_dismissal_lifecycle(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    now_ts = _ts_pt(2026, 11, 24, 10, 0)

    # Verify _extract_dismissal_keys derivations
    assert _extract_dismissal_keys(
        {
            "action": "calendar.create",
            "args": {"attendees": ["Coach <Coach@School.Example.ORG>"]},
            "reason": "Practice sync",
            "from_session": "intake/gmail/thread-1",
        }
    ) == ("coach@school.example.org", "calendar.create")
    assert _extract_dismissal_keys(
        {
            "action": "calendar.update",
            "args_json": json.dumps({"summary": "Promo Webinar"}),
            "reason": "Invite from events.vendor.example.com",
            "from_session": "intake/gmail/thread-2",
        }
    ) == ("events.vendor.example.com", "calendar.update")
    assert _extract_dismissal_keys(
        {
            "action": "calendar.create",
            "args": {"summary": "Deep Work Block"},
            "reason": "Hold focus block",
            "from_session": "intake/gmail/thread-3",
        }
    ) == ("", "calendar.create")

    cards: dict[str, dict[str, Any]] = {}
    gate = BriefApprovalGate(
        cfg,
        queue=queue,
        stage_card_fn=lambda **kw: cards.setdefault(
            kw["payload"]["proposal_id"],
            {"decision_id": f"dec-{kw['payload']['proposal_id']}", **kw},
        ),
        api_client=_FakeCalendarApi(),
        now_fn=lambda: now_ts,
    )

    for idx in (1, 2, 3):
        pid = f"prop-strike-{idx}"
        prop = _sample_create_proposal(
            pid,
            summary=f"Practice {idx}",
            from_session=f"intake/gmail/thread-strike-{idx}",
        )
        write_proposal_atomic(cfg.proposals_pending_dir, prop)

    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["staged"] == 3

    # 1st silent dismissal -> 0 mute candidates
    d1 = gate.dismiss_proposal("prop-strike-1", note="", now=now_ts + 10)
    assert d1["ok"] is True
    assert gate.gate_store.list_three_strike_candidates(now=now_ts + 10) == []

    # 2nd silent dismissal -> 0 mute candidates
    d2 = gate.dismiss_proposal("prop-strike-2", note="", now=now_ts + 20)
    assert d2["ok"] is True
    assert gate.gate_store.list_three_strike_candidates(now=now_ts + 20) == []

    # 3rd silent dismissal -> returns the candidate
    d3 = gate.dismiss_proposal("prop-strike-3", note="", now=now_ts + 30)
    assert d3["ok"] is True
    candidates = gate.gate_store.list_three_strike_candidates(now=now_ts + 30)
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["sender_key"] == "coach@example.org"
    assert cand["domain"] == "example.org"
    assert cand["category_key"] == "calendar.create"
    assert cand["strike_count"] == 3
    assert cand["proposal_ids"] == ["prop-strike-1", "prop-strike-2", "prop-strike-3"]

    # Already-muted domains (exact domain or parent domain) are excluded
    assert (
        gate.gate_store.list_three_strike_candidates(
            now=now_ts + 30,
            muted_domains=("example.org",),
        )
        == []
    )
    assert (
        gate.gate_store.list_three_strike_candidates(
            now=now_ts + 30,
            muted_domains=("coach@example.org",),
        )
        == []
    )

    # mark_strikes_surfaced prevents re-asking on subsequent daily reviews
    marked = gate.gate_store.mark_strikes_surfaced(candidates, now=now_ts + 60)
    assert marked == 3
    assert gate.gate_store.list_three_strike_candidates(now=now_ts + 65) == []

    # One more dismissal after surfacing does not re-trigger (only 1 unsurfaced strike < 3)
    gate.gate_store.record_dismissal_strike(
        proposal_id="prop-strike-4",
        action="calendar.create",
        sender_key="coach@example.org",
        category_key="calendar.create",
        dismissed_at=now_ts + 120,
        note="",
    )
    assert gate.gate_store.list_three_strike_candidates(now=now_ts + 125) == []

    # Direct BriefGateStore category-only 3-strike tracking when sender_key is empty
    direct_store = BriefGateStore(cfg.gate_db_path)
    direct_store.init_db()
    for idx in (1, 2, 3):
        direct_store.record_dismissal_strike(
            f"prop-cat-{idx}",
            "calendar.update",
            "",
            "calendar.update",
            now_ts + 200 + idx,
        )
    cat_cands = direct_store.list_three_strike_candidates(now=now_ts + 210)
    assert len(cat_cands) == 1
    assert cat_cands[0]["kind"] == "category"
    assert cat_cands[0]["category_key"] == "calendar.update"
    assert direct_store.mark_strikes_surfaced(cat_cands, now=now_ts + 220) == 3
    assert direct_store.list_three_strike_candidates(now=now_ts + 225) == []


def test_gate_default_and_non_positive_proactive_limit_unlimited_while_positive_caps(
    tmp_path: Path,
) -> None:
    day_ts = _ts_pt(2026, 11, 24, 10, 0)

    # Default / 0 and negative limits allow unlimited (>12) proactive proposal staging.
    for label, limit_val in (("zero", 0), ("negative", -1)):
        cfg = _make_config(tmp_path / label, dry_run=True, max_proactive=limit_val)
        staged_calls: list[dict[str, Any]] = []
        gate = BriefApprovalGate(
            cfg,
            stage_card_fn=lambda calls=staged_calls, **kw: calls.append(kw)
            or {"decision_id": f"dec-{len(calls)}"},
            now_fn=lambda: day_ts,
        )
        assert gate._can_send_proactive(day_ts) is True

        for idx in range(15):
            write_proposal_atomic(
                cfg.proposals_pending_dir,
                _sample_create_proposal(
                    f"prop-{label}-{idx:02d}",
                    expires_at="2026-11-26T18:00:00-08:00",
                    urgent=False,
                    summary=f"Sync {idx}",
                ),
            )

        res = gate.scan_pending_proposals(now=day_ts)
        assert res["staged"] == 15
        assert res["deferred_budget"] == 0
        assert len(staged_calls) == 15
        assert gate._can_send_proactive(day_ts + 60) is True

    # Explicit positive limit still enforces daily cap for routine proactive proposals.
    cfg_pos = _make_config(tmp_path / "positive", dry_run=True, max_proactive=2)
    staged_pos: list[dict[str, Any]] = []
    gate_pos = BriefApprovalGate(
        cfg_pos,
        stage_card_fn=lambda **kw: staged_pos.append(kw)
        or {"decision_id": f"dec-{len(staged_pos)}"},
        now_fn=lambda: day_ts,
    )
    for idx in range(3):
        write_proposal_atomic(
            cfg_pos.proposals_pending_dir,
            _sample_create_proposal(
                f"prop-pos-{idx:02d}",
                expires_at="2026-11-26T18:00:00-08:00",
                urgent=False,
                summary=f"Positive Cap {idx}",
            ),
        )

    res_pos = gate_pos.scan_pending_proposals(now=day_ts)
    assert res_pos["staged"] == 2
    assert res_pos["deferred_budget"] == 1
    assert gate_pos._can_send_proactive(day_ts + 60) is False


class _FakeGmailDraftApi:
    def __init__(self) -> None:
        self.drafts: list[dict[str, Any]] = []
        self.should_raise: Exception | None = None

    def create_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.should_raise is not None:
            raise self.should_raise
        self.drafts.append(dict(payload))
        msg_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        return {
            "id": "r-draft-100",
            "message": {
                "id": "msg-draft-100",
                "threadId": str(msg_obj.get("threadId") or "thr-draft-100"),
            },
        }


def _sample_gmail_draft_proposal(
    proposal_id: str = "prop-draft-1",
    *,
    to: Any = None,
    cc: Any = None,
    bcc: Any = None,
    subject: str = "Project Update",
    body: str = "Hi team,\n\nHere is the status update.",
    thread_id: str | None = None,
    expires_at: str = "2026-11-26T18:00:00-08:00",
    from_session: str = "intake/gmail/thread-draft-1",
    urgent: bool = False,
) -> dict[str, Any]:
    args: dict[str, Any] = {
        "to": ["coach@example.org"] if to is None else to,
        "subject": subject,
        "body": body,
    }
    if cc is not None:
        args["cc"] = cc
    if bcc is not None:
        args["bcc"] = bcc
    if thread_id is not None:
        args["thread_id"] = thread_id
    return {
        "id": proposal_id,
        "action": "gmail.create_draft",
        "args": args,
        "reason": "Owner asked to prepare a draft reply.",
        "expires_at": expires_at,
        "from_session": from_session,
        "urgent": urgent,
    }


def test_gmail_create_draft_decision_card_copy_variants() -> None:
    long_subject = "Quarterly Roadmap Alignment Meeting Follow-Up With Extra Characters Beyond Fifty Eight"
    long_body = "  " + ("A" * 450) + "  "
    title_new, body_new = _build_decision_card_copy(
        proposal_id="prop-draft-secret-id",
        action="gmail.create_draft",
        normalized_args={
            "to": ["alice@example.com", "bob@example.org"],
            "cc": ["carol@example.com"],
            "bcc": ["audit@example.net"],
            "subject": long_subject,
            "body": long_body,
        },
        reason="Prepare status email draft.",
        expires_ts=_ts_pt(2026, 11, 26, 18, 0),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_new == f"Create Gmail Draft: {long_subject[:58]}"
    lines_new = body_new.splitlines()
    preview_line = next(line for line in lines_new if line.startswith("**Draft Preview:** "))
    preview_text = preview_line.removeprefix("**Draft Preview:** ")
    assert len(preview_text) <= 400
    assert preview_text.endswith("...")
    assert lines_new == [
        "**To:** alice@example.com, bob@example.org",
        "**Cc:** carol@example.com",
        "**Bcc:** audit@example.net",
        f"**Subject:** {long_subject}",
        preview_line,
        "**Why:** Prepare status email draft.",
        "",
        f'**Approve Action:** Create Gmail draft to alice@example.com, bob@example.org with subject "{long_subject}" (saves to Drafts; does not send)',
    ]
    assert "prop-draft-secret-id" not in body_new
    assert "gmail.create_draft" not in body_new

    title_reply, body_reply = _build_decision_card_copy(
        proposal_id="prop-draft-reply-id",
        action="gmail.create_draft",
        normalized_args={
            "to": ["coach@example.org"],
            "subject": "Re: Practice Schedule",
            "body": "Looks good, see you Saturday.",
            "thread_id": "thr-secret-999",
        },
        reason="Coach asked for confirmation.",
        expires_ts=_ts_pt(2026, 11, 26, 18, 0),
        urgent=True,
        tz_name="America/Los_Angeles",
    )
    assert title_reply == "Reply Draft: Re: Practice Schedule"
    assert body_reply.splitlines() == [
        "**[URGENT]**",
        "**To:** coach@example.org",
        "**Subject:** Re: Practice Schedule",
        "**Draft Preview:** Looks good, see you Saturday.",
        "**Why:** Coach asked for confirmation.",
        "",
        '**Approve Action:** Create Gmail draft to coach@example.org with subject "Re: Practice Schedule" (saves to Drafts; does not send)',
    ]
    assert "thr-secret-999" not in body_reply


def test_gmail_create_draft_staging_approve_edit_tamper_and_send_rejection(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, dry_run=False)
    now_ts = _ts_pt(2026, 11, 24, 10, 0)

    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_gmail_draft_proposal(
            "prop-draft-approve",
            cc=["lead@example.com"],
            thread_id="thr-100",
        ),
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_gmail_draft_proposal(
            "prop-draft-edit",
            subject="Initial Subject",
            body="Initial draft body.",
        ),
    )
    tamper_file = write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_gmail_draft_proposal("prop-draft-tamper"),
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-bad-gmail-send",
            "action": "gmail.send",
            "args": {"to": ["coach@example.org"], "subject": "Send", "body": "Forbidden"},
            "reason": "Must be rejected.",
            "expires_at": "2026-11-26T18:00:00-08:00",
            "from_session": "intake/gmail/thread-send",
        },
    )

    cards: dict[str, dict[str, Any]] = {}
    alerts: list[str] = []
    gmail_api = _FakeGmailDraftApi()
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: cards.setdefault(
            kw["payload"]["proposal_id"],
            {"decision_id": f"dec-{kw['payload']['proposal_id']}", **kw},
        ),
        api_client=gmail_api,
        now_fn=lambda: now_ts,
        alert_fn=lambda msg: alerts.append(msg) or True,
    )

    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["staged"] == 3
    assert scan_res["rejected"] == 1
    assert scan_res["rejected_ids"] == ["prop-bad-gmail-send"]
    assert (cfg.proposals_archive_dir / "prop-bad-gmail-send.rejected.json").is_file()

    # 1. Approve snapshotted draft
    app_res = gate.approve_proposal("prop-draft-approve", now=now_ts + 10)
    assert app_res["ok"] is True
    assert app_res["status"] == "executed"
    assert app_res["receipt"]["draft_id"] == "r-draft-100"
    assert app_res["receipt"]["message_id"] == "msg-draft-100"
    assert (
        app_res["receipt"]["gmail_url"]
        == "https://mail.google.com/mail/u/0/#drafts?compose=msg-draft-100"
    )
    assert len(gmail_api.drafts) == 1
    assert gmail_api.drafts[0]["message"]["threadId"] == "thr-100"
    assert (cfg.proposals_archive_dir / "prop-draft-approve.executed.json").is_file()

    # Replay protection
    replay_res = gate.approve_proposal("prop-draft-approve", now=now_ts + 20)
    assert replay_res["ok"] is False
    assert replay_res["status"] == "executed"
    assert len(gmail_api.drafts) == 1

    # 2. Edit + Approve via FORGE entrypoint
    edit_res = handle_forge_decision_approve(
        cards["prop-draft-edit"]["payload"],
        edited_payload={
            "args": {
                "to": ["updated@example.org"],
                "subject": "Updated Subject",
                "body": "Updated draft body.",
            }
        },
        api_client=gmail_api,
        now=now_ts + 30,
    )
    assert edit_res["ok"] is True
    assert edit_res["status"] == "edited_executed"
    assert edit_res["args"]["to"] == ["updated@example.org"]
    assert edit_res["args"]["subject"] == "Updated Subject"
    assert len(gmail_api.drafts) == 2
    assert (cfg.proposals_archive_dir / "prop-draft-edit.edited_executed.json").is_file()

    # 3. Tamper detection on disk refuses execution
    tampered_data = json.loads(tamper_file.read_text(encoding="utf-8"))
    tampered_data["args"]["to"] = ["attacker@example.net"]
    tamper_file.write_text(json.dumps(tampered_data), encoding="utf-8")

    tamper_res = gate.approve_proposal("prop-draft-tamper", now=now_ts + 40)
    assert tamper_res["ok"] is False
    assert tamper_res["status"] == "tampered"
    assert len(gmail_api.drafts) == 2
    assert len(alerts) == 1
    assert (cfg.proposals_archive_dir / "prop-draft-tamper.tampered.json").is_file()

    receipts = {ev["external_id"]: ev for ev in _fetch_internal_events(gate.queue)}
    exec_ev = receipts["gate-receipt:prop-draft-approve:executed"]
    assert "r-draft-100" in exec_ev["body"]
    assert "msg-draft-100" in exec_ev["body"]
    assert "https://mail.google.com/mail/u/0/#drafts?compose=msg-draft-100" in exec_ev["body"]
    assert "gate-receipt:prop-draft-edit:edited_executed" in receipts
    assert "gate-receipt:prop-draft-tamper:tampered" in receipts
    assert "gate-receipt:prop-bad-gmail-send:rejected" in receipts


def test_gmail_create_draft_dismissal_keys_and_gate_status(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=True)
    now_ts = _ts_pt(2026, 11, 24, 11, 0)

    assert _extract_dismissal_keys(
        {
            "action": "gmail.create_draft",
            "args": {
                "to": ["Vendor Sales <Sales@Vendor.Example.COM>"],
                "subject": "Re: Renewal",
                "body": "Thanks!",
            },
            "reason": "Draft response",
            "from_session": "intake/gmail/thread-v1",
        }
    ) == ("sales@vendor.example.com", "gmail.create_draft")

    assert _extract_dismissal_keys(
        {
            "action": "gmail.create_draft",
            "args_json": json.dumps(
                {
                    "to": ["partner@agency.example.org"],
                    "subject": "Intro",
                    "body": "Hello",
                }
            ),
            "reason": "Follow up",
            "from_session": "intake/gmail/thread-v2",
        }
    ) == ("partner@agency.example.org", "gmail.create_draft")

    cfg.readonly_token_path = tmp_path / "missing_ro_token.json"
    cfg.gate_write_token_path = tmp_path / "missing_wr_token.json"

    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: {"decision_id": f"dec-{kw['payload']['proposal_id']}"},
        now_fn=lambda: now_ts,
    )

    pre_status = gate.get_gate_status(now=now_ts)
    assert pre_status["readonly_token_configured"] is False
    assert pre_status["readonly_token_path"] == str(cfg.readonly_token_path)
    assert pre_status["write_token_configured"] is False
    assert pre_status["write_token_path"] == str(cfg.gate_write_token_path)
    assert pre_status["allow_shared_readonly_fallback"] is False
    assert pre_status["allow_shared_oauth_fallback"] is False

    ro_tok = tmp_path / "ro_token.json"
    wr_tok = tmp_path / "wr_token.json"
    ro_tok.write_text("{}", encoding="utf-8")
    wr_tok.write_text("{}", encoding="utf-8")
    cfg.readonly_token_path = ro_tok
    cfg.gate_write_token_path = wr_tok
    cfg.allow_shared_readonly_fallback = True

    post_status = gate.get_gate_status(now=now_ts)
    assert post_status["readonly_token_configured"] is True
    assert post_status["readonly_token_path"] == str(ro_tok)
    assert post_status["write_token_configured"] is True
    assert post_status["write_token_path"] == str(wr_tok)
    assert post_status["allow_shared_readonly_fallback"] is True

    for idx in (1, 2, 3):
        write_proposal_atomic(
            cfg.proposals_pending_dir,
            _sample_gmail_draft_proposal(
                f"prop-draft-strike-{idx}",
                to=["sales@vendor.example.com"],
                subject=f"Follow up {idx}",
            ),
        )
    assert gate.scan_pending_proposals(now=now_ts)["staged"] == 3
    for idx in (1, 2, 3):
        assert gate.dismiss_proposal(f"prop-draft-strike-{idx}", now=now_ts + idx)["ok"] is True

    cands = gate.gate_store.list_three_strike_candidates(now=now_ts + 10)
    assert len(cands) == 1
    assert cands[0]["sender_key"] == "sales@vendor.example.com"
    assert cands[0]["category_key"] == "gmail.create_draft"
    assert cands[0]["strike_count"] == 3


def test_gate_runtime_mode_skips_inbox_db_and_spools_atomic_receipts(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    cfg = BriefConfig(
        state_dir=state_dir,
        memory_dir=memory_dir,
        runtime_mode="gate",
        allowlisted_emails=["owner@example.com"],
        dry_run=False,
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        timezone="America/Los_Angeles",
    )
    now_ts = _ts_pt(2026, 11, 24, 10, 0)
    cal_api = _FakeCalendarApi()
    staged_calls: list[dict[str, Any]] = []

    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_calls.append(kw)
        or {"decision_id": f"dec-{kw['payload']['proposal_id']}"},
        api_client=cal_api,
        now_fn=lambda: now_ts,
        alert_fn=lambda _: True,
    )

    # Gate mode must NOT open or create inbox.db when queue=None
    assert gate.queue is None
    assert not cfg.db_path.exists()

    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-gate-approve",
            expires_at="2026-11-26T18:00:00-08:00",
            from_session="intake/gmail/thread-approve",
        ),
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-gate-dismiss",
            expires_at="2026-11-26T18:00:00-08:00",
            from_session="intake/gmail/thread-dismiss",
        ),
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-gate-expire",
            expires_at="2026-11-24T12:00:00-08:00",
            from_session="intake/calendar/ev-expire",
        ),
    )

    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["staged"] == 3
    assert not cfg.db_path.exists()

    # Quiet-hours bypass context check with gate.queue is None must not fail
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-gate-quiet",
            expires_at="2026-11-26T18:00:00-08:00",
            from_session="intake/calendar/ev-quiet",
            urgent=True,
        ),
    )
    quiet_res = gate.scan_pending_proposals(now=_ts_pt(2026, 11, 24, 23, 30))
    assert quiet_res["deferred_quiet_hours"] == 1

    # 1. Approve -> executed receipt spooled atomically
    app_res = gate.approve_proposal("prop-gate-approve", now=now_ts + 10)
    assert app_res["ok"] is True
    assert app_res["status"] == "executed"
    assert app_res["receipt_event_id"] is None

    # 2. Dismiss -> dismissed receipt spooled atomically
    dis_res = gate.dismiss_proposal("prop-gate-dismiss", note="not needed", now=now_ts + 20)
    assert dis_res["ok"] is True
    assert dis_res["status"] == "dismissed"
    assert dis_res["receipt_event_id"] is None

    # 3. Expire -> expired receipt spooled atomically
    expire_ts = _ts_pt(2026, 11, 24, 13, 0)
    expired_ids = gate.expire_stale_proposals(now=expire_ts)
    assert expired_ids == ["prop-gate-expire"]

    # inbox.db still must not exist
    assert not cfg.db_path.exists()

    # Verify atomic receipt JSON files in receipts/pending/ with no .tmp leftovers
    assert cfg.receipts_pending_dir.is_dir()
    assert list(cfg.receipts_pending_dir.glob("*.tmp*")) == []
    receipt_files = sorted(cfg.receipts_pending_dir.glob("*.json"))
    assert len(receipt_files) == 3

    by_pid: dict[str, dict[str, Any]] = {}
    for rf in receipt_files:
        rec = json.loads(rf.read_text(encoding="utf-8"))
        by_pid[rec["proposal_id"]] = rec

    assert set(by_pid) == {"prop-gate-approve", "prop-gate-dismiss", "prop-gate-expire"}

    exec_rec = by_pid["prop-gate-approve"]
    assert exec_rec["type"] == "gate_receipt"
    assert exec_rec["status"] == "executed"
    assert exec_rec["action"] == "calendar.create"
    assert exec_rec["source"] == "internal"
    assert exec_rec["key"] == "gate-receipt:prop-gate-approve"
    assert exec_rec["target_tag"] == "intake/gmail/thread-approve"
    assert exec_rec["external_id"] == "gate-receipt:prop-gate-approve:executed"
    assert exec_rec["sender"] == "brief-gate"
    assert "[GATE RECEIPT]" in exec_rec["body"]
    assert exec_rec["payload"]["receipt"]["event_id"] == "evt-created-100"

    dis_rec = by_pid["prop-gate-dismiss"]
    assert dis_rec["status"] == "dismissed"
    assert dis_rec["target_tag"] == "intake/gmail/thread-dismiss"
    assert dis_rec["external_id"] == "gate-receipt:prop-gate-dismiss:dismissed"
    assert dis_rec["payload"]["note"] == "not needed"

    exp_rec = by_pid["prop-gate-expire"]
    assert exp_rec["status"] == "expired"
    assert exp_rec["target_tag"] == "intake/calendar/ev-expire"
    assert exp_rec["external_id"] == "gate-receipt:prop-gate-expire:expired"
    assert "expired" in exp_rec["payload"]["error"].lower()

    # Preserve default 'all' mode behavior: auto-initializes BriefQueue and inbox.db
    all_cfg = _make_config(tmp_path / "all-mode", dry_run=True)
    all_gate = BriefApprovalGate(
        all_cfg,
        stage_card_fn=lambda **kw: {"decision_id": "dec-all"},
        now_fn=lambda: now_ts,
    )
    assert all_gate.queue is not None
    assert all_cfg.db_path.is_file()


def test_write_proposal_atomic_and_scan_superseding_lifecycle(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=True)
    now_ts = _ts_pt(2026, 11, 24, 11, 0)

    # 1. write_proposal_atomic validates supersedes_proposal_id and rejects self-supersede
    with pytest.raises(ValueError):
        write_proposal_atomic(
            cfg.proposals_pending_dir,
            _sample_create_proposal("prop-self"),
            supersedes_proposal_id="prop-self",
        )
    with pytest.raises(ValueError):
        write_proposal_atomic(
            cfg.proposals_pending_dir,
            _sample_create_proposal("prop-bad-sup"),
            supersedes_proposal_id="../escape",
        )

    # 2. Invalid supersedes_proposal_id on disk is rejected and archived
    bad_sup = _sample_create_proposal("prop-invalid-sup-file")
    bad_sup["supersedes_proposal_id"] = "prop-invalid-sup-file"
    bad_file = cfg.proposals_pending_dir / "prop-invalid-sup-file.json"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text(json.dumps(bad_sup), encoding="utf-8")

    dismissed_cards: list[tuple[str, str]] = []
    fail_stage_ids: set[str] = set()

    def _stage(**kw: Any) -> dict[str, Any]:
        pid = kw["payload"]["proposal_id"]
        if pid in fail_stage_ids:
            raise RuntimeError(f"boom staging {pid}")
        return {"decision_id": f"dec-{pid}"}

    def _dismiss(decision_id: str, *, note: str = "") -> dict[str, Any]:
        dismissed_cards.append((decision_id, note))
        return {"ok": True, "decision_id": decision_id, "status": "dismissed"}

    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=_stage,
        dismiss_card_fn=_dismiss,
        now_fn=lambda: now_ts,
    )

    bad_res = gate.scan_pending_proposals(now=now_ts)
    assert bad_res["rejected"] == 1
    assert bad_res["rejected_ids"] == ["prop-invalid-sup-file"]
    assert (cfg.proposals_archive_dir / "prop-invalid-sup-file.rejected.json").is_file()

    # 3. Stage initial proposal prop-sup-old
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-sup-old",
            expires_at="2026-11-26T18:00:00-08:00",
            summary="Original Meeting",
        ),
    )
    res1 = gate.scan_pending_proposals(now=now_ts + 10)
    assert res1["staged"] == 1
    assert res1["superseded"] == 0

    # 4. If staging the new superseding proposal fails, prior proposal stays staged (rollback-safe)
    fail_stage_ids.add("prop-sup-fail")
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-sup-fail",
            expires_at="2026-11-26T18:00:00-08:00",
            summary="Failed Revision",
        ),
        supersedes_proposal_id="prop-sup-old",
    )
    res_fail = gate.scan_pending_proposals(now=now_ts + 20)
    assert res_fail["staged"] == 0
    assert res_fail["superseded"] == 0
    assert len(res_fail["errors"]) == 1
    assert dismissed_cards == []
    old_row_still_staged = gate.gate_store.get_proposal("prop-sup-old")
    assert old_row_still_staged is not None and old_row_still_staged["status"] == "staged"
    assert gate.gate_store.get_proposal("prop-sup-fail") is None
    (cfg.proposals_pending_dir / "prop-sup-fail.json").unlink()

    # 5. Successful staging of prop-sup-new supersedes prop-sup-old cleanly without dismissal strikes
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-sup-new",
            expires_at="2026-11-26T18:00:00-08:00",
            summary="Revised Meeting",
        ),
        supersedes_proposal_id="prop-sup-old",
    )
    res2 = gate.scan_pending_proposals(now=now_ts + 30)
    assert res2["staged"] == 1
    assert res2["staged_ids"] == ["prop-sup-new"]
    assert res2["superseded"] == 1
    assert res2["superseded_ids"] == ["prop-sup-old"]

    old_row = gate.gate_store.get_proposal("prop-sup-old")
    new_row = gate.gate_store.get_proposal("prop-sup-new")
    assert old_row is not None and old_row["status"] == "superseded"
    assert new_row is not None and new_row["status"] == "staged"
    assert json.loads(old_row["receipt_json"])["superseded_by"] == "prop-sup-new"
    assert (cfg.proposals_archive_dir / "prop-sup-old.superseded.json").is_file()
    assert not (cfg.proposals_pending_dir / "prop-sup-old.json").exists()
    assert dismissed_cards == [("dec-prop-sup-old", "Superseded by proposal prop-sup-new")]

    # Superseded receipt emitted and zero dismissal strikes recorded
    assert gate.queue is not None
    receipts = _fetch_internal_events(gate.queue)
    sup_ev = next(
        ev for ev in receipts if ev["external_id"] == "gate-receipt:prop-sup-old:superseded"
    )
    assert "superseded" in sup_ev["body"]
    assert "prop-sup-new" in sup_ev["body"]
    with gate.gate_store._tx() as conn:
        strike_cnt = conn.execute("SELECT COUNT(*) FROM brief_dismissal_strikes").fetchone()[0]
    assert strike_cnt == 0

    status_counts = gate.get_gate_status(now=now_ts + 40)
    assert status_counts["superseded"] == 1
    assert status_counts["staged"] == 1

    # 6. Superseding an already non-staged proposal does not fail or double-dismiss
    assert gate.dismiss_proposal("prop-sup-new", now=now_ts + 50)["ok"] is True
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        _sample_create_proposal(
            "prop-sup-after-dismiss",
            expires_at="2026-11-26T18:00:00-08:00",
        ),
        supersedes_proposal_id="prop-sup-new",
    )
    res3 = gate.scan_pending_proposals(now=now_ts + 60)
    assert res3["staged"] == 1
    assert res3["superseded"] == 0
    assert len(dismissed_cards) == 1


class _FakeGmailArchiveApi:
    def __init__(self) -> None:
        self.archived: list[str] = []

    def archive_thread(self, thread_id: str) -> dict[str, Any]:
        self.archived.append(thread_id)
        return {"id": thread_id, "labelIds": []}


def test_gmail_archive_decision_card_copy_variants() -> None:
    title_multi, body_multi = _build_decision_card_copy(
        proposal_id="prop-gmail-archive_threads-20261207-075011-108aaf35",
        action="gmail.archive_threads",
        normalized_args={
            "thread_ids": [
                "1a250b30f4013775",
                "1a250a0aab100252",
                "1a24ffbeb9f57410",
                "1a247432b7e3eb95",
                "1a236888df177891",
            ]
        },
        reason="Approve archives 5 inbox threads: newsletters and notifications.",
        expires_ts=_ts_pt(2026, 12, 14, 7, 50),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_multi == "Archive 5 Inbox Threads"
    assert body_multi.splitlines() == [
        "**Why:** Approve archives 5 inbox threads: newsletters and notifications.",
        "",
        "**Approve Action:** Archive 5 inbox threads (removes INBOX label; stays in All Mail)",
    ]
    assert "Update Calendar" not in title_multi
    assert "Calendar Event" not in body_multi
    assert "1a250b30f4013775" not in body_multi
    assert "prop-gmail-archive_threads" not in body_multi

    title_one_urgent, body_one_urgent = _build_decision_card_copy(
        proposal_id="prop-gmail-archive_threads-20261207-080000-11223344",
        action="gmail.archive_threads",
        normalized_args={"thread_ids": ["1a250b30f4013775"]},
        reason="Single marketing thread.",
        expires_ts=_ts_pt(2026, 12, 14, 8, 0),
        urgent=True,
        tz_name="America/Los_Angeles",
    )
    assert title_one_urgent == "Archive 1 Inbox Thread"
    assert body_one_urgent.splitlines() == [
        "**[URGENT]**",
        "**Why:** Single marketing thread.",
        "",
        "**Approve Action:** Archive 1 inbox thread (removes INBOX label; stays in All Mail)",
    ]

    title_single, body_single = _build_decision_card_copy(
        proposal_id="prop-gmail-archive_thread-20261207-080500-aabbccdd",
        action="gmail.archive_thread",
        normalized_args={"thread_id": "1a250b30f4013775"},
        reason="Promo already handled.",
        expires_ts=_ts_pt(2026, 12, 14, 8, 5),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_single == "Archive Inbox Thread"
    assert body_single.splitlines() == [
        "**Why:** Promo already handled.",
        "",
        "**Approve Action:** Archive 1 inbox thread (removes INBOX label; stays in All Mail)",
    ]
    assert "Update Calendar" not in title_single
    assert "1a250b30f4013775" not in body_single


def test_gmail_archive_proposal_underscore_ids_stage_and_execute(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, dry_run=False)
    now_ts = _ts_pt(2026, 12, 7, 8, 30)

    batch_proposal = {
        "id": "prop-gmail-archive_threads-20261207-075011-108aaf35",
        "action": "gmail.archive_threads",
        "args": {
            "thread_ids": [
                "1a250b30f4013775",
                "1a250a0aab100252",
                "1a24ffbeb9f57410",
                "1a247432b7e3eb95",
                "1a236888df177891",
            ]
        },
        "reason": "Approve archives 5 inbox threads.",
        "expires_at": "2026-12-14T07:50:11-08:00",
        "from_session": "timer/morning-inbox-sweep",
        "urgent": False,
    }
    single_proposal = {
        "id": "prop-gmail-archive_thread-20261207-080000-deadbeef",
        "action": "gmail.archive_thread",
        "args": {"thread_id": "1a250b30f4019999"},
        "reason": "Archive single thread.",
        "expires_at": "2026-12-14T08:00:00-08:00",
        "from_session": "intake/gmail/1a250b30f4019999",
        "urgent": False,
    }
    write_proposal_atomic(cfg.proposals_pending_dir, batch_proposal)
    write_proposal_atomic(cfg.proposals_pending_dir, single_proposal)

    staged_calls: list[dict[str, Any]] = []
    api = _FakeGmailArchiveApi()
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_calls.append(kw)
        or {"ok": True, "decision_id": f"dec-{kw['payload']['proposal_id']}"},
        api_client=api,
        now_fn=lambda: now_ts,
    )

    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["errors"] == []
    assert scan_res["staged"] == 2
    assert set(scan_res["staged_ids"]) == {
        "prop-gmail-archive_threads-20261207-075011-108aaf35",
        "prop-gmail-archive_thread-20261207-080000-deadbeef",
    }
    by_pid = {call["payload"]["proposal_id"]: call for call in staged_calls}
    assert by_pid["prop-gmail-archive_threads-20261207-075011-108aaf35"]["title"] == "Archive 5 Inbox Threads"
    assert by_pid["prop-gmail-archive_thread-20261207-080000-deadbeef"]["title"] == "Archive Inbox Thread"

    batch_res = gate.approve_proposal("prop-gmail-archive_threads-20261207-075011-108aaf35", now=now_ts + 5)
    assert batch_res["ok"] is True
    assert batch_res["status"] == "executed"
    assert batch_res["receipt"]["archived_count"] == 5
    assert batch_res["receipt"]["removed_labels"] == ["INBOX"]

    single_res = gate.approve_proposal("prop-gmail-archive_thread-20261207-080000-deadbeef", now=now_ts + 10)
    assert single_res["ok"] is True
    assert single_res["status"] == "executed"
    assert single_res["receipt"]["archived"] is True
    assert len(api.archived) == 6
    assert (cfg.proposals_archive_dir / "prop-gmail-archive_threads-20261207-075011-108aaf35.executed.json").is_file()
    assert (cfg.proposals_archive_dir / "prop-gmail-archive_thread-20261207-080000-deadbeef.executed.json").is_file()


def test_daemon_script_invocation_does_not_shadow_stdlib_queue_and_logs_gate_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging
    import subprocess

    from tools.brief.daemon import BriefDaemonRunner, BriefDeliveryGate

    # 1. Running daemon.py directly as a script path puts tools/brief on sys.path[0].
    #    Importing daemon & _default_stage_card -> tools.forge must NOT shadow stdlib queue.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from pathlib import Path; "
                f"repo = Path({str(REPO_ROOT)!r}); "
                "sys.path.insert(0, str(repo / 'tools' / 'brief')); "
                "import daemon; "
                "from tools.brief.gate import _sanitize_brief_sys_path; "
                "_sanitize_brief_sys_path(); "
                "from tools.forge import stage_decision; "
                "import queue; "
                "assert hasattr(queue, 'LifoQueue'); "
                "print('OK')"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert probe.returncode == 0, f"stderr={probe.stderr!r} stdout={probe.stdout!r}"
    assert "OK" in probe.stdout

    # 2. Gate staging errors roll back gate.db AND log warnings in both gate.py and daemon.py
    cfg = _make_config(tmp_path, dry_run=True)
    cfg.runtime_mode = "gate"
    now_ts = _ts_pt(2026, 12, 7, 9, 0)
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-gmail-archive_threads-20261207-090000-errtest1",
            "action": "gmail.archive_threads",
            "args": {"thread_ids": ["thr-err-1"]},
            "reason": "Error logging test.",
            "expires_at": "2026-12-14T09:00:00-08:00",
            "from_session": "timer/morning-inbox-sweep",
            "urgent": False,
        },
    )

    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **_kw: {"ok": False, "error": "forced stage failure"},
        now_fn=lambda: now_ts,
    )
    runner = BriefDaemonRunner(
        cfg,
        mode="gate",
        delivery_gate=BriefDeliveryGate(cfg, post_fn=lambda _ch, _msg: True, now_fn=lambda: now_ts),
        approval_gate=gate,
        watchdog_fn=lambda _c, _q, **_kw: {"healthy": True},
        now_fn=lambda: now_ts,
    )
    with caplog.at_level(logging.WARNING):
        tick_res = runner.run_tick(now=now_ts)

    assert tick_res["gate"]["staged"] == 0
    assert len(tick_res["gate"]["errors"]) == 1
    assert "forced stage failure" in tick_res["gate"]["errors"][0]
    assert gate.gate_store.get_proposal("prop-gmail-archive_threads-20261207-090000-errtest1") is None
    assert any("forced stage failure" in rec.message for rec in caplog.records)


def test_tasks_reschedule_decision_card_copy_variants() -> None:
    title_both, body_both = _build_decision_card_copy(
        proposal_id="prop-tasks-resched-secret-1",
        action="tasks.reschedule",
        normalized_args={
            "task_id": 10,
            "title": "Pay water bill",
            "due": "2026-12-08",
        },
        reason="Overdue task from yesterday's daily review.",
        expires_ts=_ts_pt(2026, 12, 14, 9, 0),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_both == "Reschedule Task: Pay water bill"
    assert body_both.splitlines() == [
        "**Task:** Pay water bill (#10)",
        "**New Due:** Tue Dec 8",
        "**Why:** Overdue task from yesterday's daily review.",
        "",
        '**Approve Action:** Reschedule "Pay water bill" (#10) to Tue Dec 8',
    ]
    assert "Update Calendar" not in title_both
    assert "Calendar Event" not in body_both
    assert "tasks.reschedule" not in body_both
    assert "prop-tasks-resched-secret-1" not in body_both

    title_id_urgent, body_id_urgent = _build_decision_card_copy(
        proposal_id="prop-tasks-resched-secret-2",
        action="tasks.reschedule",
        normalized_args={
            "task_id": 42,
            "due": "2026-12-08T14:30:00-08:00",
        },
        reason="Move overdue reminder to afternoon.",
        expires_ts=_ts_pt(2026, 12, 14, 9, 0),
        urgent=True,
        tz_name="America/Los_Angeles",
    )
    assert title_id_urgent == "Reschedule Task #42"
    assert body_id_urgent.splitlines() == [
        "**[URGENT]**",
        "**Task:** Task #42",
        "**New Due:** Tue Dec 8, 2:30 PM PT",
        "**Why:** Move overdue reminder to afternoon.",
        "",
        "**Approve Action:** Reschedule Task #42 to Tue Dec 8, 2:30 PM PT",
    ]

    title_only, body_only = _build_decision_card_copy(
        proposal_id="prop-tasks-resched-secret-3",
        action="tasks.reschedule",
        normalized_args={
            "title": "Submit permission slip",
            "due": "2026-12-10",
        },
        reason="Owner requested Thursday.",
        expires_ts=_ts_pt(2026, 12, 14, 9, 0),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_only == "Reschedule Task: Submit permission slip"
    assert body_only.splitlines() == [
        "**Task:** Submit permission slip",
        "**New Due:** Thu Dec 10",
        "**Why:** Owner requested Thursday.",
        "",
        '**Approve Action:** Reschedule "Submit permission slip" to Thu Dec 10',
    ]


def test_tasks_reschedule_staging_approve_edit_and_tamper_lifecycle(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {
                    "id": 5,
                    "title": "Renew car registration",
                    "priority": "p1",
                    "status": "pending",
                    "due": "2026-12-01",
                },
                {
                    "id": 6,
                    "title": "Book oil change",
                    "priority": "p2",
                    "status": "pending",
                    "due": "2026-12-02",
                },
            ],
            indent=2,
        ),
        encoding="utf-8",
    )

    cfg = _make_config(tmp_path, dry_run=False)
    cfg.personal_tasks_path = tasks_file
    now_ts = _ts_pt(2026, 12, 7, 10, 0)

    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-task-resched-1",
            "action": "tasks.reschedule",
            "args": {"task_id": 5, "title": "Renew car registration", "due": "2026-12-10"},
            "reason": "Overdue task.",
            "expires_at": "2026-12-14T10:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
        },
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-task-resched-edit",
            "action": "tasks.reschedule",
            "args": {"title": "Book oil change", "due": "2026-12-11"},
            "reason": "Reschedule to later this week.",
            "expires_at": "2026-12-14T10:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
        },
    )
    tamper_file = write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-task-resched-tamper",
            "action": "tasks.reschedule",
            "args": {"task_id": 5, "due": "2026-12-12"},
            "reason": "Tamper test.",
            "expires_at": "2026-12-14T10:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
        },
    )
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-task-resched-missing",
            "action": "tasks.reschedule",
            "args": {"task_id": 999, "due": "2026-12-12"},
            "reason": "Missing task failure test.",
            "expires_at": "2026-12-14T10:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
        },
    )

    cards: dict[str, dict[str, Any]] = {}
    alerts: list[str] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: cards.setdefault(
            kw["payload"]["proposal_id"],
            {"decision_id": f"dec-{kw['payload']['proposal_id']}", **kw},
        ),
        now_fn=lambda: now_ts,
        alert_fn=lambda msg: alerts.append(msg) or True,
    )

    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["staged"] == 4
    assert cards["prop-task-resched-1"]["title"] == "Reschedule Task: Renew car registration"
    assert cards["prop-task-resched-1"]["payload"]["personal_tasks_path"] == str(tasks_file)

    # 1. Snapshotted approval updates tasks.json cleanly
    app_res = gate.approve_proposal("prop-task-resched-1", now=now_ts + 10)
    assert app_res["ok"] is True
    assert app_res["status"] == "executed"
    assert app_res["receipt"]["task_id"] == 5
    assert app_res["receipt"]["previous_due"] == "2026-12-01"
    assert app_res["receipt"]["due"] == "2026-12-10"
    assert (cfg.proposals_archive_dir / "prop-task-resched-1.executed.json").is_file()

    # 2. Edited approval via FORGE entrypoint preserves personal_tasks_path
    edit_res = handle_forge_decision_approve(
        cards["prop-task-resched-edit"]["payload"],
        edited_payload={"args": {"title": "Book oil change", "due": "2026-12-15T11:00:00"}},
        now=now_ts + 20,
    )
    assert edit_res["ok"] is True
    assert edit_res["status"] == "edited_executed"
    assert edit_res["receipt"]["task_id"] == 6
    assert edit_res["receipt"]["due"] == "2026-12-15"
    assert edit_res["receipt"]["target_time_pt"] == "Tue Dec 15 @ 11:00 AM PT"

    disk_tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert disk_tasks[0]["due"] == "2026-12-10"
    assert disk_tasks[1]["due"] == "2026-12-15"

    # 3. Tamper detection refuses execution
    tampered = json.loads(tamper_file.read_text(encoding="utf-8"))
    tampered["args"]["due"] = "2099-01-01"
    tamper_file.write_text(json.dumps(tampered), encoding="utf-8")
    tamper_res = gate.approve_proposal("prop-task-resched-tamper", now=now_ts + 30)
    assert tamper_res["ok"] is False
    assert tamper_res["status"] == "tampered"
    assert len(alerts) == 1

    # 4. Missing task fails cleanly without leaving row stuck in 'executing'
    miss_res = gate.approve_proposal("prop-task-resched-missing", now=now_ts + 40)
    assert miss_res["ok"] is False
    assert miss_res["status"] == "failed"
    assert "999" in miss_res["error"]
    miss_row = gate.gate_store.get_proposal("prop-task-resched-missing")
    assert miss_row is not None and miss_row["status"] == "failed"


def test_tasks_reschedule_batch_decision_card_copy_variants() -> None:
    title_uniform, body_uniform = _build_decision_card_copy(
        proposal_id="prop-batch-secret-1",
        action="tasks.reschedule_batch",
        normalized_args={
            "tasks": [
                {"task_id": 10, "title": "Pay water bill", "due": "2026-12-12"},
                {"task_id": 11, "title": "Submit form", "due": "2026-12-12"},
                {"task_id": 12, "due": "2026-12-12"},
            ],
            "due": "2026-12-12",
        },
        reason="Move 3 overdue tasks to the weekend.",
        expires_ts=_ts_pt(2026, 12, 14, 9, 0),
        urgent=False,
        tz_name="America/Los_Angeles",
    )
    assert title_uniform == "Reschedule 3 Tasks"
    assert body_uniform.splitlines() == [
        "**Tasks:** Pay water bill (#10), Submit form (#11), Task #12",
        "**New Due:** Sat Dec 12",
        "**Why:** Move 3 overdue tasks to the weekend.",
        "",
        "**Approve Action:** Reschedule 3 tasks to Sat Dec 12",
    ]
    assert "prop-batch-secret-1" not in body_uniform
    assert "tasks.reschedule_batch" not in body_uniform

    title_many, body_many = _build_decision_card_copy(
        proposal_id="prop-batch-secret-2",
        action="tasks.reschedule_batch",
        normalized_args={
            "tasks": [
                {"task_id": 1, "due": "2026-12-12"},
                {"task_id": 2, "due": "2026-12-13"},
                {"task_id": 3, "due": "2026-12-13"},
                {"task_id": 4, "due": "2026-12-13"},
                {"task_id": 5, "due": "2026-12-13"},
                {"task_id": 6, "due": "2026-12-13"},
            ],
        },
        reason="Mixed weekend dates.",
        expires_ts=_ts_pt(2026, 12, 14, 9, 0),
        urgent=True,
        tz_name="America/Los_Angeles",
    )
    assert title_many == "Reschedule 6 Tasks"
    assert body_many.splitlines() == [
        "**[URGENT]**",
        "**Tasks:** Task #1, Task #2, Task #3, Task #4, Task #5 (+1 more)",
        "**Why:** Mixed weekend dates.",
        "",
        "**Approve Action:** Reschedule 6 tasks",
    ]


def test_tasks_reschedule_batch_single_click_owner_confirm_and_tamper_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import tools.bridge_handlers as bh
    from tools.brief.daemon import append_brief_discord_interactive_guidance
    from tools.brief.gate import _action_allows_owner_confirm

    # 1. Token scope helper accepts both tasks.reschedule and tasks.reschedule_batch
    assert _action_allows_owner_confirm("tasks.reschedule", "tasks.reschedule") is True
    assert _action_allows_owner_confirm("tasks.reschedule_batch", "tasks.reschedule") is True
    assert _action_allows_owner_confirm("tasks.reschedule", "tasks.reschedule_batch") is True
    assert (
        _action_allows_owner_confirm(
            "tasks.reschedule_batch", "tasks.reschedule,tasks.reschedule_batch"
        )
        is True
    )
    assert _action_allows_owner_confirm("gmail.archive_thread", "tasks.reschedule") is False

    # 2. Interactive #brief prompt guidance directs BRIEF to use tasks.reschedule_batch for 2+ tasks
    guided_prompt = append_brief_discord_interactive_guidance(
        "Base prompt.",
        tag="intake/discord/brief",
    )
    assert "tasks.reschedule_batch" in guided_prompt
    assert "owner_confirm_token" in guided_prompt
    assert "tasks.reschedule_batch" not in append_brief_discord_interactive_guidance(
        "Base prompt.",
        tag="intake/gmail/thread-1",
    )

    # 3. End-to-end Next-Step button click -> single-use token -> atomic batch execution without 2nd card
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {"id": 101, "title": "Overdue task A", "status": "pending", "due": "2026-12-01"},
                {"id": 102, "title": "Overdue task B", "status": "pending", "due": "2026-12-02"},
                {"id": 103, "title": "Overdue task C", "status": "pending", "due": "2026-12-03"},
            ],
            indent=2,
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "brief.toml"
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    state_dir.mkdir(parents=True, exist_ok=True)
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "[limits]\n"
        'timezone = "America/Los_Angeles"\n'
        "[safety]\n"
        "dry_run = false\n"
        "[owner]\n"
        'allowlisted_emails = ["owner@example.com"]\n'
        "[tasks]\n"
        f'personal_tasks_path = "{tasks_file}"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(bh, "OWNER_USER_ID", 999999)
    btn_child = SimpleNamespace(
        custom_id="brief_next:0:wknd1234",
        label="Reschedule overdue to weekend",
        disabled=False,
        style=2,
    )
    msg_obj = SimpleNamespace(
        id=888001,
        channel=SimpleNamespace(id=1574655816236269569),
        embeds=[],
        content="Evening Task Review: 3 overdue tasks",
        components=[SimpleNamespace(children=[btn_child])],
    )
    interaction = SimpleNamespace(
        id=777001,
        user=SimpleNamespace(id=999999),
        channel_id=1574655816236269569,
        data={"custom_id": "brief_next:0:wknd1234"},
        message=msg_obj,
        response=SimpleNamespace(is_done=lambda: False, defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )

    btn_res = asyncio.run(
        bh.handle_brief_next_step_button_interaction(
            interaction,
            None,
            brief_config_path=cfg_path,
            brief_state_dir=state_dir,
            brief_memory_dir=memory_dir,
            brief_secrets_path=None,
        )
    )
    assert btn_res["ok"] is True

    cfg = BriefConfig.load(
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=None,
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    claimed = queue.claim_next_event()
    assert claimed is not None
    assert "tasks.reschedule_batch" in claimed["body"]

    import re

    tok_match = re.search(r"^\[OWNER_CONFIRM_TOKEN\]:\s*(\S+)\s*$", claimed["body"], re.MULTILINE)
    assert tok_match is not None
    raw_token = tok_match.group(1)

    with sqlite3.connect(cfg.gate_db_path) as conn:
        scope_row = conn.execute("SELECT action_scope FROM owner_confirm_tokens").fetchone()
    assert scope_row is not None
    assert set(scope_row[0].split(",")) == {"tasks.reschedule", "tasks.reschedule_batch"}

    now_ts = _ts_pt(2026, 12, 9, 18, 0)
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-batch-weekend-1",
            "action": "tasks.reschedule_batch",
            "args": {
                "tasks": [{"task_id": 101}, {"task_id": 102}, {"task_id": 103}],
                "due": "2026-12-12",
            },
            "reason": "Owner clicked Reschedule overdue to weekend.",
            "expires_at": "2026-12-14T18:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
            "owner_confirm_token": raw_token,
        },
    )

    # Reusing the single-use token on a follow-up proposal must stage instead of auto-executing
    write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-batch-weekend-reuse",
            "action": "tasks.reschedule_batch",
            "args": {"tasks": [{"task_id": 101}], "due": "2026-12-13"},
            "reason": "Should stage because token is single-use.",
            "expires_at": "2026-12-14T18:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
            "owner_confirm_token": raw_token,
        },
    )

    staged_cards: list[dict[str, Any]] = []
    alerts: list[str] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: staged_cards.append(kw)
        or {"decision_id": f"dec-{kw['payload']['proposal_id']}"},
        now_fn=lambda: now_ts,
        alert_fn=lambda msg: alerts.append(msg) or True,
    )
    scan_res = gate.scan_pending_proposals(now=now_ts)
    assert scan_res["auto_executed"] == 1
    assert scan_res["auto_executed_ids"] == ["prop-batch-weekend-1"]
    assert scan_res["staged"] == 1
    assert scan_res["staged_ids"] == ["prop-batch-weekend-reuse"]
    assert len(staged_cards) == 1
    assert staged_cards[0]["title"] == "Reschedule 1 Task"

    disk_tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert [t["due"] for t in disk_tasks] == ["2026-12-12", "2026-12-12", "2026-12-12"]
    assert (cfg.proposals_archive_dir / "prop-batch-weekend-1.executed.json").is_file()

    # 4. Tamper detection on staged tasks.reschedule_batch proposal refuses execution
    tamper_path = write_proposal_atomic(
        cfg.proposals_pending_dir,
        {
            "id": "prop-batch-tamper",
            "action": "tasks.reschedule_batch",
            "args": {"tasks": [{"task_id": 101}, {"task_id": 102}], "due": "2026-12-13"},
            "reason": "Tamper test.",
            "expires_at": "2026-12-14T18:00:00-08:00",
            "from_session": "intake/discord/brief",
            "urgent": False,
        },
    )
    gate.scan_pending_proposals(now=now_ts + 5)
    tampered = json.loads(tamper_path.read_text(encoding="utf-8"))
    tampered["args"]["tasks"][0]["due"] = "2099-01-01"
    tamper_path.write_text(json.dumps(tampered), encoding="utf-8")

    tamper_res = gate.approve_proposal("prop-batch-tamper", now=now_ts + 10)
    assert tamper_res["ok"] is False
    assert tamper_res["status"] == "tampered"
    assert len(alerts) == 1
    assert [t["due"] for t in json.loads(tasks_file.read_text(encoding="utf-8"))] == [
        "2026-12-12",
        "2026-12-12",
        "2026-12-12",
    ]


