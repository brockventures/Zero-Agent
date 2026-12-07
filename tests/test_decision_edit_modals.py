"""Unit tests for plain-English FORGE plan edit modals and DB-verified gate bypass."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import discord

from tools.forge import (
    OWNER_USER_ID,
    BriefProposalEditModal,
    BriefProposalPlainEnglishEditModal,
    ForgeDecisionEditModal,
    ForgePlanEditModal,
    PlainEnglishRevisionModal,
    SendMailEditModal,
    _build_decision_card_components,
    _build_general_revision_wake_prompt,
    _build_plan_revision_wake_prompt,
    _format_modal_label,
    _load_plan_chunks_from_payload,
    _post_decision_card_rest,
    _resolve_decision_approve_label,
    _summarize_chunk_for_edit_modal,
    build_decision_edit_modal,
    evaluate_plan_approval_gate,
    execute_approval_card,
    get_db_connection,
    init_forge_db,
    stage_decision,
)


def _make_chunks(count: int) -> list[dict]:
    return [
        {
            "title": f"Implement Module Step {i + 1} With Long Descriptive Title",
            "instructions": f"Update module_{i + 1}.py to add plain-English validation and unit coverage.",
            "target_files": [f"tools/module_{i + 1}.py", f"tests/test_module_{i + 1}.py"],
        }
        for i in range(count)
    ]


def _write_plan_file(tmp_path: Path, chunks: list[dict], *, title: str = "Test Multi-Step Build") -> Path:
    plan_path = tmp_path / "plan.json"
    plan_data = {
        "title": title,
        "repo": "/workspace",
        "origin_channel_id": "1234567890",
        "context_fact_sheet": ["Maintain clean module boundaries."],
        "chunks": chunks,
    }
    plan_path.write_text(json.dumps(plan_data, indent=2), encoding="utf-8")
    return plan_path


def _make_interaction(user_id: int = OWNER_USER_ID, channel_id: int = 1234567890) -> MagicMock:
    interaction = MagicMock()
    interaction.user = MagicMock()
    interaction.user.id = user_id
    interaction.channel_id = channel_id
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    interaction.message = MagicMock()
    interaction.message.components = []
    interaction.message.edit = AsyncMock()
    return interaction


def test_format_modal_label_and_chunk_summary() -> None:
    label = _format_modal_label("Step 1: ", "Very   Long Step Title That Exceeds Discord Modal Limit", max_len=45)
    assert len(label) <= 45
    assert label.startswith("Step 1: ")
    assert label.endswith("...")

    empty_label = _format_modal_label("Step 2: ", "   ", max_len=45)
    assert empty_label == "Step 2"
    assert len(empty_label) <= 45

    summary = _summarize_chunk_for_edit_modal(
        {
            "title": "Add Modal Helper",
            "instructions": "Build clean summary.\n\n\n\nKeep lines tight.",
            "target_files": [f"tools/f{i}.py" for i in range(7)],
        },
        max_len=120,
    )
    assert len(summary) <= 120
    assert "Add Modal Helper" in summary


def test_load_plan_chunks_from_payload_variants(tmp_path: Path) -> None:
    plan_file = _write_plan_file(tmp_path, _make_chunks(2))
    plan_dict, chunks = _load_plan_chunks_from_payload({"plan_file": str(plan_file)})
    assert plan_dict["title"] == "Test Multi-Step Build"
    assert len(chunks) == 2

    plan_dict_2, chunks_2 = _load_plan_chunks_from_payload({"plan_path": str(plan_file)})
    assert plan_dict_2["title"] == "Test Multi-Step Build"
    assert len(chunks_2) == 2

    inline_plan = {"title": "Inline", "chunks": _make_chunks(1)}
    plan_dict_3, chunks_3 = _load_plan_chunks_from_payload({"plan": inline_plan})
    assert plan_dict_3["title"] == "Inline"
    assert len(chunks_3) == 1

    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    assert _load_plan_chunks_from_payload({"plan_file": str(bad_file)}) == ({}, [])
    assert _load_plan_chunks_from_payload({"plan_file": str(tmp_path / "missing.json")}) == ({}, [])
    assert _load_plan_chunks_from_payload({}) == ({}, [])


def test_forge_plan_edit_modal_layout_for_2_4_6_and_0_chunks(tmp_path: Path) -> None:
    # 2 chunks -> 2 step inputs + 1 extra notes input = 3 items
    p2 = _write_plan_file(tmp_path, _make_chunks(2))
    m2 = ForgePlanEditModal("dec-2", {"plan_file": str(p2)})
    assert m2.title == "Edit Build Steps"
    assert len(m2.children) == 3
    assert len(m2.step_inputs) == 2
    assert m2.extra_input.label == "Extra Notes / Add Step (Optional)"
    assert all(isinstance(c, discord.ui.TextInput) and len(c.label) <= 45 for c in m2.children)

    # 4 chunks -> 4 step inputs + 1 extra notes input = 5 items
    p4 = _write_plan_file(tmp_path, _make_chunks(4))
    m4 = ForgePlanEditModal("dec-4", {"plan_file": str(p4)})
    assert len(m4.children) == 5
    assert len(m4.step_inputs) == 4
    assert m4.extra_input.label == "Extra Notes / Add Step (Optional)"
    assert all(len(c.label) <= 45 for c in m4.children)

    # 6 chunks -> 4 step inputs + 1 overflow box pre-filled with steps 5-6 = 5 items
    p6 = _write_plan_file(tmp_path, _make_chunks(6))
    m6 = ForgePlanEditModal("dec-6", {"plan_file": str(p6)})
    assert len(m6.children) == 5
    assert len(m6.step_inputs) == 4
    assert m6.extra_input.label == "Steps 5-6 & Extra Notes"
    assert "Step 5:" in (m6.extra_input.default or "")
    assert "Step 6:" in (m6.extra_input.default or "")
    assert len(m6.extra_input.default or "") <= 4000
    assert all(len(c.label) <= 45 for c in m6.children)

    # 0 chunks / missing plan_file -> 1 required fallback box
    m0 = ForgePlanEditModal("dec-0", {"plan_file": str(tmp_path / "does_not_exist.json")})
    assert len(m0.children) == 1
    assert m0.extra_input.label == "Requested Changes (Plain English)"
    assert m0.extra_input.required is True


def test_forge_plan_edit_modal_rejects_non_owner(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    p2 = _write_plan_file(tmp_path, _make_chunks(2))
    staged = stage_decision(
        category="forge",
        title="Plan Edit Test",
        summary="Stage 2-chunk build",
        handler_type="forge_enqueue",
        payload={"plan_file": str(p2), "title": "Plan Edit Test", "chunk_count": 2},
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    wake_cb = AsyncMock()
    modal = ForgePlanEditModal(staged["decision_id"], {"plan_file": str(p2)}, db_path=db_file, on_wake_callback=wake_cb)
    interaction = _make_interaction(user_id=999999999)

    asyncio.run(modal.on_submit(interaction))

    interaction.response.send_message.assert_awaited_once()
    assert "Only the system owner" in interaction.response.send_message.call_args.args[0]
    wake_cb.assert_not_called()
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT status FROM forge_decisions WHERE id = ?", (staged["decision_id"],)).fetchone()
        assert row["status"] == "pending"


def test_forge_plan_edit_modal_submit_edit_remove_and_wake(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    p3 = _write_plan_file(tmp_path, _make_chunks(3))
    payload = {"plan_file": str(p3), "title": "Test Multi-Step Build", "chunk_count": 3}
    staged = stage_decision(
        category="forge",
        title="Test Multi-Step Build",
        summary="Stage 3-chunk build",
        handler_type="forge_enqueue",
        payload=payload,
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]
    wake_cb = AsyncMock()
    modal = ForgePlanEditModal(dec_id, payload, db_path=db_file, on_wake_callback=wake_cb)

    # Step 1: edited, Step 2: cleared/removed, Step 3: unchanged, Extra notes added
    modal.step_inputs[0]._value = "Revise Step 1 to also support CSV export."
    modal.step_inputs[1]._value = "   "
    modal.extra_input._value = "Add a regression test for empty CSV input."

    interaction = _make_interaction(user_id=OWNER_USER_ID, channel_id=1542081375287640084)
    with patch("tools.forge._finalize_decision_card_message", new=AsyncMock()) as mock_finalize:
        asyncio.run(modal.on_submit(interaction))

    mock_finalize.assert_awaited_once()
    fin_res = mock_finalize.call_args.args[1]
    assert fin_res["status"] == "edited_approved"
    assert "Approved & Executed (Edited)" in fin_res["formatted_embed"]["footer"]["text"]

    wake_cb.assert_awaited_once()
    wake_prompt, target_cid, cb_dec_id = wake_cb.call_args.args
    assert cb_dec_id == dec_id
    assert target_cid == 1542081375287640084
    assert "[DECISION CARD EDIT LAUNCH]" in wake_prompt
    assert f'"approved_edit_of_decision_id": "{dec_id}"' in wake_prompt
    assert '"serialize_repo": true' in wake_prompt
    assert "validate_forge_plan" in wake_prompt
    assert "Step 1" in wake_prompt and "EDITED" in wake_prompt
    assert "Step 2" in wake_prompt and "REMOVED" in wake_prompt
    assert "Step 3" in wake_prompt and "UNCHANGED" in wake_prompt
    assert "Add a regression test for empty CSV input." in wake_prompt

    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "edited_approved"
        assert row["resolved_at"] is not None
        assert row["receipt_text"] == "Recompiling edited plan & launching straight into #forge..."
        stored_payload = json.loads(row["payload_json"])
        statuses = {s["step_number"]: s["status"] for s in stored_payload["edited_steps"]}
        assert statuses == {1: "edited", 2: "removed", 3: "unchanged"}
        assert stored_payload["extra_notes"] == "Add a regression test for empty CSV input."


def test_forge_plan_edit_modal_overflow_clear_and_all_cleared_guard(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    p6 = _write_plan_file(tmp_path, _make_chunks(6))
    payload = {"plan_file": str(p6), "title": "Six Step Build", "chunk_count": 6}
    staged = stage_decision(
        category="forge",
        title="Six Step Build",
        summary="Stage 6-chunk build",
        handler_type="forge_enqueue",
        payload=payload,
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]

    # 1. Clearing all boxes rejects ephemerally without touching DB or waking agent
    wake_cb = AsyncMock()
    modal_all_clear = ForgePlanEditModal(dec_id, payload, db_path=db_file, on_wake_callback=wake_cb)
    for ti in modal_all_clear.step_inputs:
        ti._value = ""
    modal_all_clear.extra_input._value = ""
    interaction = _make_interaction()
    asyncio.run(modal_all_clear.on_submit(interaction))

    interaction.followup.send.assert_awaited_once()
    assert "All build steps were cleared" in interaction.followup.send.call_args.args[0]
    wake_cb.assert_not_called()
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT status FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "pending"

    # 2. Clearing only overflow box marks Steps 5 & 6 as removed
    modal_overflow_clear = ForgePlanEditModal(dec_id, payload, db_path=db_file, on_wake_callback=wake_cb)
    modal_overflow_clear.extra_input._value = ""
    with patch("tools.forge._finalize_decision_card_message", new=AsyncMock()):
        asyncio.run(modal_overflow_clear.on_submit(_make_interaction()))

    wake_cb.assert_awaited_once()
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT payload_json, status FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "edited_approved"
        stored = json.loads(row["payload_json"])
        statuses = {s["step_number"]: s["status"] for s in stored["edited_steps"]}
        assert statuses[5] == "removed"
        assert statuses[6] == "removed"


def test_forge_plan_edit_modal_already_resolved_does_not_wake(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    p2 = _write_plan_file(tmp_path, _make_chunks(2))
    payload = {"plan_file": str(p2), "title": "Race Build", "chunk_count": 2}
    staged = stage_decision(
        category="forge",
        title="Race Build",
        summary="Stage 2-chunk build",
        handler_type="forge_enqueue",
        payload=payload,
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]

    # Simulate another click approving/dismissing the card before modal submit lands
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE forge_decisions SET status = 'dismissed', resolved_at = ? WHERE id = ?",
            (time.time(), dec_id),
        )

    wake_cb = AsyncMock()
    modal = ForgePlanEditModal(dec_id, payload, db_path=db_file, on_wake_callback=wake_cb)
    modal.step_inputs[0]._value = "Edited step 1"
    interaction = _make_interaction()
    with patch("tools.forge._finalize_decision_card_message", new=AsyncMock()) as mock_finalize:
        asyncio.run(modal.on_submit(interaction))

    wake_cb.assert_not_called()
    mock_finalize.assert_awaited_once()
    interaction.followup.send.assert_awaited_once()
    assert "already been resolved" in interaction.followup.send.call_args.args[0]


def test_build_plan_revision_wake_prompt_contains_required_directives() -> None:
    prompt = _build_plan_revision_wake_prompt(
        "dec-abc123",
        "/tmp/plan.json",
        {"title": "My Build", "repo": "/workspace", "origin_channel_id": "1542081375287640084"},
        [
            {"step_number": 1, "title": "Step One", "status": "edited", "updated": "Use async SQLite"},
            {"step_number": 2, "title": "Step Two", "status": "removed", "updated": ""},
        ],
        "Ensure ruff check passes.",
    )
    assert "[DECISION CARD EDIT LAUNCH]" in prompt
    assert '"approved_edit_of_decision_id": "dec-abc123"' in prompt
    assert '"serialize_repo": true' in prompt
    assert "validate_forge_plan" in prompt
    assert "Use async SQLite" in prompt
    assert "Ensure ruff check passes." in prompt


def test_evaluate_plan_approval_gate_db_verified_edit_bypass(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    in_flight = tmp_path / "in_flight_turn.json"
    batch_state = tmp_path / "batch_guard_state.json"

    def _insert_decision(dec_id: str, handler_type: str, status: str, resolved_at: float | None) -> None:
        with get_db_connection(db_file) as conn:
            conn.execute(
                """
                INSERT INTO forge_decisions (
                    id, category, title, summary, handler_type, payload_json,
                    channel_id, status, expires_at, created_at, resolved_at
                ) VALUES (?, 'forge', 'Title', 'Summary', ?, '{}', 1542081375287640084, ?, ?, ?, ?)
                """,
                (dec_id, handler_type, status, time.time() + 3600, time.time(), resolved_at),
            )

    now = time.time()
    _insert_decision("dec-valid-edit", "forge_enqueue", "edited_approved", now - 60.0)
    _insert_decision("dec-stale-edit", "forge_enqueue", "edited_approved", now - 1900.0)
    _insert_decision("dec-wrong-handler", "shell", "edited_approved", now - 60.0)
    _insert_decision("dec-wrong-status", "forge_enqueue", "pending", now - 60.0)

    base_plan = {
        "title": "Edited Multi-Chunk Plan",
        "origin_channel_id": "1542081375287640084",
        "chunks": _make_chunks(2),
    }

    # Valid recent edited_approved forge_enqueue decision bypasses gate
    needs, reasons = evaluate_plan_approval_gate(
        {**base_plan, "approved_edit_of_decision_id": "dec-valid-edit"},
        batch_state_path=batch_state,
        in_flight_path=in_flight,
        db_path=db_file,
    )
    assert needs is False
    assert reasons == []

    # Explicit requires_approval=True overrides DB bypass
    needs_req, reasons_req = evaluate_plan_approval_gate(
        {**base_plan, "approved_edit_of_decision_id": "dec-valid-edit", "requires_approval": True},
        batch_state_path=batch_state,
        in_flight_path=in_flight,
        db_path=db_file,
    )
    assert needs_req is True
    assert any("requires_approval" in r for r in reasons_req)

    # Stale (>1800s), spoofed/missing, wrong handler_type, and wrong status must NOT bypass
    for bad_id in ("dec-stale-edit", "dec-spoofed-nonexistent", "dec-wrong-handler", "dec-wrong-status"):
        needs_bad, reasons_bad = evaluate_plan_approval_gate(
            {**base_plan, "approved_edit_of_decision_id": bad_id},
            batch_state_path=batch_state,
            in_flight_path=in_flight,
            db_path=db_file,
        )
        assert needs_bad is True, f"Expected {bad_id} not to bypass gate"
        assert reasons_bad


def test_send_mail_edit_modal_prefill_and_constraints() -> None:
    modal_list = SendMailEditModal(
        "dec-mail-1",
        {
            "to": ["alice@example.com", "bob@example.com"],
            "cc": ["carol@example.com", "dave@example.com"],
            "subject": "Quarterly Review",
            "text": "Fallback text body",
            "attachments": ["/tmp/report.pdf"],
            "thread_id": "thr-123",
        },
    )
    assert modal_list.title == "Edit Outbound Email"
    assert len(modal_list.title) <= 45
    assert len(modal_list.children) == 4
    assert all(isinstance(c, discord.ui.TextInput) and len(c.label) <= 45 for c in modal_list.children)
    assert modal_list.to_input.default == "alice@example.com, bob@example.com"
    assert modal_list.cc_input.default == "carol@example.com, dave@example.com"
    assert modal_list.cc_input.required is False
    assert modal_list.subject_input.default == "Quarterly Review"
    assert modal_list.body_input.default == "Fallback text body"

    modal_long = SendMailEditModal(
        "dec-mail-long",
        {
            "to": "a" * 500,
            "cc": "c" * 500,
            "subject": "s" * 500,
            "body": "b" * 4500,
        },
    )
    assert len(modal_long.to_input.default or "") == 300
    assert len(modal_long.cc_input.default or "") == 300
    assert len(modal_long.subject_input.default or "") == 300
    assert len(modal_long.body_input.default or "") == 4000


def test_send_mail_edit_modal_submit_and_error_handling(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    payload = {
        "to": "alice@example.com",
        "cc": "oldcc@example.com",
        "subject": "Initial Subject",
        "body": "Initial body",
        "text": "Initial body",
        "attachments": ["/tmp/spec.pdf"],
        "reply_to": "reply@example.com",
        "in_reply_to": "<msg1@example.com>",
        "thread_id": "thr-999",
    }

    # Non-owner is rejected before deferring or executing
    modal_unauth = SendMailEditModal("dec-mail-unauth", payload, db_path=db_file)
    unauth_interaction = _make_interaction(user_id=999999999)
    with patch("tools.forge.execute_decision") as mock_exec:
        asyncio.run(modal_unauth.on_submit(unauth_interaction))
    unauth_interaction.response.send_message.assert_awaited_once()
    assert "Only the system owner" in unauth_interaction.response.send_message.call_args.args[0]
    mock_exec.assert_not_called()

    # Empty required field returns ephemeral warning without executing
    modal_empty = SendMailEditModal("dec-mail-empty", payload, db_path=db_file)
    modal_empty.subject_input._value = "   "
    empty_interaction = _make_interaction()
    with patch("tools.forge.execute_decision") as mock_exec:
        asyncio.run(modal_empty.on_submit(empty_interaction))
    empty_interaction.followup.send.assert_awaited_once()
    assert "required" in empty_interaction.followup.send.call_args.args[0].lower()
    mock_exec.assert_not_called()

    # Valid submit merges onto current_payload, syncs 'text', drops cleared 'cc', preserves metadata
    modal_ok = SendMailEditModal("dec-mail-ok", payload, db_path=db_file)
    modal_ok.to_input._value = "bob@example.com"
    modal_ok.cc_input._value = "  "
    modal_ok.subject_input._value = "Updated Subject"
    modal_ok.body_input._value = "Updated body content."
    ok_interaction = _make_interaction()

    with (
        patch(
            "tools.forge.execute_decision",
            return_value={"ok": True, "formatted_embed": {"title": "✅ Email Sent"}},
        ) as mock_exec,
        patch("tools.forge._disable_decision_card_buttons", new=AsyncMock()) as mock_disable,
        patch("tools.forge._finalize_decision_card_message", new=AsyncMock()) as mock_finalize,
    ):
        asyncio.run(modal_ok.on_submit(ok_interaction))

    mock_disable.assert_awaited_once()
    mock_finalize.assert_awaited_once()
    mock_exec.assert_called_once()
    override = mock_exec.call_args.kwargs["override_payload"]
    assert override["to"] == "bob@example.com"
    assert "cc" not in override
    assert override["subject"] == "Updated Subject"
    assert override["body"] == "Updated body content."
    assert override["text"] == "Updated body content."
    assert override["attachments"] == ["/tmp/spec.pdf"]
    assert override["reply_to"] == "reply@example.com"
    assert override["in_reply_to"] == "<msg1@example.com>"
    assert override["thread_id"] == "thr-999"
    ok_interaction.followup.send.assert_not_called()

    # Failed execution sends ephemeral error followup
    modal_fail = SendMailEditModal("dec-mail-fail", payload, db_path=db_file)
    fail_interaction = _make_interaction()
    with (
        patch("tools.forge.execute_decision", return_value={"ok": False, "error": "SMTP timeout"}),
        patch("tools.forge._disable_decision_card_buttons", new=AsyncMock()),
        patch("tools.forge._finalize_decision_card_message", new=AsyncMock()),
    ):
        asyncio.run(modal_fail.on_submit(fail_interaction))
    fail_interaction.followup.send.assert_awaited_once()
    assert "SMTP timeout" in fail_interaction.followup.send.call_args.args[0]


def test_plain_english_revision_modal_submit_and_guards(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    payload = {"service": "plex", "action": "restart", "host": "host1"}
    staged = stage_decision(
        category="ops",
        title="Restart Plex Container",
        summary="Restart plex service on Host 1",
        handler_type="docker_compose",
        payload=payload,
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]

    # Non-owner rejected
    wake_cb = AsyncMock()
    modal_unauth = PlainEnglishRevisionModal(
        dec_id,
        payload,
        handler_type="docker_compose",
        db_path=db_file,
        on_wake_callback=wake_cb,
        title="Restart Plex Container",
        summary="Restart plex service on Host 1",
    )
    assert modal_unauth.title == "Revise Staged Action"
    assert len(modal_unauth.children) == 1
    assert modal_unauth.changes_input.label == "Requested Changes (Plain English)"
    assert len(modal_unauth.changes_input.label) <= 45
    assert len(modal_unauth.changes_input.placeholder or "") <= 100

    unauth_interaction = _make_interaction(user_id=999999999)
    asyncio.run(modal_unauth.on_submit(unauth_interaction))
    unauth_interaction.response.send_message.assert_awaited_once()
    wake_cb.assert_not_called()

    # Whitespace-only input rejected ephemerally before touching DB
    modal_blank = PlainEnglishRevisionModal(
        dec_id,
        payload,
        handler_type="docker_compose",
        db_path=db_file,
        on_wake_callback=wake_cb,
    )
    modal_blank.changes_input._value = "   \n  "
    blank_interaction = _make_interaction()
    asyncio.run(modal_blank.on_submit(blank_interaction))
    blank_interaction.followup.send.assert_awaited_once()
    assert "requested changes" in blank_interaction.followup.send.call_args.args[0].lower()
    wake_cb.assert_not_called()
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT status FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "pending"

    # Valid submission updates DB atomically, finalizes message, and wakes agent
    modal_ok = PlainEnglishRevisionModal(
        dec_id,
        payload,
        handler_type="docker_compose",
        db_path=db_file,
        on_wake_callback=wake_cb,
        title="Restart Plex Container",
        summary="Restart plex service on Host 1",
    )
    modal_ok.changes_input._value = "Run docker compose pull plex first, then up -d."
    ok_interaction = _make_interaction(user_id=OWNER_USER_ID, channel_id=1542081375287640084)

    with patch("tools.forge._finalize_decision_card_message", new=AsyncMock()) as mock_finalize:
        asyncio.run(modal_ok.on_submit(ok_interaction))

    mock_finalize.assert_awaited_once()
    fin_res = mock_finalize.call_args.args[1]
    assert fin_res["status"] == "edited_approved"
    assert "Approved & Executed (Edited)" in fin_res["formatted_embed"]["footer"]["text"]
    assert "Approved & Executed (Edited)" in fin_res["formatted_card"]

    wake_cb.assert_awaited_once()
    wake_prompt, target_cid, cb_dec_id = wake_cb.call_args.args
    assert cb_dec_id == dec_id
    assert target_cid == 1542081375287640084
    assert "[DECISION CARD EDIT LAUNCH]" in wake_prompt
    assert "Restart Plex Container" in wake_prompt
    assert "docker_compose" in wake_prompt
    assert "Run docker compose pull plex first, then up -d." in wake_prompt
    assert "NO second approval gate" in wake_prompt

    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "edited_approved"
        assert row["resolved_at"] is not None
        assert row["receipt_text"] == "Applying plain-English edits & executing..."
        stored = json.loads(row["payload_json"])
        assert stored["requested_changes"] == "Run docker compose pull plex first, then up -d."
        assert "[DECISION CARD EDIT LAUNCH]" in (row["wake_prompt"] or "")

    # Submitting again after already resolved must suppress wake callback
    wake_cb_second = AsyncMock()
    modal_race = PlainEnglishRevisionModal(
        dec_id,
        payload,
        handler_type="docker_compose",
        db_path=db_file,
        on_wake_callback=wake_cb_second,
    )
    modal_race.changes_input._value = "Another change"
    race_interaction = _make_interaction()
    with patch("tools.forge._finalize_decision_card_message", new=AsyncMock()) as mock_finalize_race:
        asyncio.run(modal_race.on_submit(race_interaction))

    wake_cb_second.assert_not_called()
    mock_finalize_race.assert_awaited_once()
    race_interaction.followup.send.assert_awaited_once()
    assert "already been resolved" in race_interaction.followup.send.call_args.args[0]


def test_general_revision_wake_prompt_truncates_huge_payload() -> None:
    huge_payload = {"command": "echo " + ("x" * 6000)}
    prompt = _build_general_revision_wake_prompt(
        "dec-huge",
        title="Large Shell Command",
        summary="Run big payload",
        handler_type="shell",
        current_payload=huge_payload,
        requested_changes="Only print the first 10 characters.",
    )
    assert len(prompt) <= 3900
    assert "[DECISION CARD EDIT LAUNCH]" in prompt
    assert "Only print the first 10 characters." in prompt
    payload_section = prompt.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert len(payload_section) <= 3000


def test_build_decision_edit_modal_routing(tmp_path: Path) -> None:
    plan_file = _write_plan_file(tmp_path, _make_chunks(2))
    wake_cb = AsyncMock()

    brief_modal = build_decision_edit_modal(
        "dec-brief",
        " BRIEF_PROPOSAL ",
        {
            "action": "calendar.create",
            "args": {
                "summary": "Dentist",
                "start": "2026-12-10T10:00:00-08:00",
                "end": "2026-12-10T11:00:00-08:00",
            },
        },
        db_path=tmp_path / "f.db",
        on_wake_callback=wake_cb,
        channel_id=1542081375287640084,
        title="Ignored Title",
        summary="Ignored Summary",
    )
    assert isinstance(brief_modal, BriefProposalPlainEnglishEditModal)
    assert brief_modal.on_wake_callback is wake_cb
    assert brief_modal.channel_id == 1542081375287640084
    assert brief_modal.card_title == "Ignored Title"
    assert brief_modal.card_summary == "Ignored Summary"

    # Backward compatibility check for BriefProposalEditModal
    legacy_brief_modal = BriefProposalEditModal(
        "dec-brief-legacy",
        {
            "action": "calendar.create",
            "args": {
                "summary": "Dentist",
                "start": "2026-12-10T10:00:00-08:00",
                "end": "2026-12-10T11:00:00-08:00",
            },
        },
        db_path=tmp_path / "f.db",
    )
    assert legacy_brief_modal.title == "Edit BRIEF Event"

    plan_modal = build_decision_edit_modal(
        "dec-plan",
        "forge_enqueue",
        {"plan_file": str(plan_file)},
        db_path=tmp_path / "f.db",
        on_wake_callback=wake_cb,
        channel_id=1542081375287640084,
        title="Build Title",
        summary="Build Summary",
    )
    assert isinstance(plan_modal, ForgePlanEditModal)
    assert plan_modal.on_wake_callback is wake_cb
    assert plan_modal.channel_id == 1542081375287640084

    mail_modal = build_decision_edit_modal(
        "dec-mail",
        "SEND_MAIL",
        {"to": "user@example.com", "subject": "Hi", "body": "Hello"},
        db_path=tmp_path / "f.db",
        on_wake_callback=wake_cb,
        channel_id=1542081375287640084,
    )
    assert isinstance(mail_modal, SendMailEditModal)

    for handler in ("shell", "shell_cmd", "docker_compose", "gh_merge", "bridge_reload", "file_delete", "custom"):
        rev_modal = build_decision_edit_modal(
            f"dec-{handler}",
            handler,
            {"command": "ls -la"},
            db_path=tmp_path / "f.db",
            on_wake_callback=wake_cb,
            channel_id=1542081375287640084,
            title="Op Title",
            summary="Op Summary",
        )
        assert isinstance(rev_modal, PlainEnglishRevisionModal)
        assert rev_modal.handler_type == handler
        assert rev_modal.on_wake_callback is wake_cb
        assert rev_modal.channel_id == 1542081375287640084
        assert rev_modal.card_title == "Op Title"
        assert rev_modal.card_summary == "Op Summary"

    # Backward compatibility check for ForgeDecisionEditModal
    legacy_modal = ForgeDecisionEditModal("dec-legacy", {"command": "echo ok"}, db_path=tmp_path / "f.db")
    assert legacy_modal.title == "Edit Staged Action"


def _run_staged_send_mail(
    tmp_path: Path,
    payload: dict,
    *,
    returncode: int = 0,
    stderr: str = "",
) -> tuple[dict, list[str], dict]:
    db_file = tmp_path / "forge_send_mail_test.db"
    init_forge_db(db_file)
    staged = stage_decision(
        category="email",
        title="Send Email",
        summary="Dispatch outbound email",
        handler_type="send_mail",
        payload=payload,
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    mock_proc = MagicMock(returncode=returncode, stdout="", stderr=stderr)
    with patch("tools.forge.subprocess.run", return_value=mock_proc) as mock_run:
        res = execute_approval_card(staged["decision_id"], user_id=OWNER_USER_ID, db_path=db_file)
    mock_run.assert_called_once()
    cmd = mock_run.call_args.args[0]
    kwargs = mock_run.call_args.kwargs
    return res, cmd, kwargs


def test_execute_approval_card_send_mail_minimal_omits_optional_flags(tmp_path: Path) -> None:
    res, cmd, kwargs = _run_staged_send_mail(
        tmp_path,
        {
            "to": "alice@example.com",
            "subject": "Status Update",
            "body": "Everything is green.",
            "cc": "   ",
            "attachments": [None, "   "],
            "thread_id": "",
            "from_email": "  ",
            "is_draft": False,
        },
    )
    assert res["ok"] is True
    assert res["status"] == "approved"
    assert res["receipt"] == "Email dispatched to `alice@example.com`"
    assert kwargs["env"]["FORGE_APPROVED_CARD_EXECUTION"] == "1"
    assert cmd[1].endswith("tools/send_mail.py")
    assert cmd[2:] == [
        "--to",
        "alice@example.com",
        "--subject",
        "Status Update",
        "--body",
        "Everything is green.",
    ]
    for omitted in ("--cc", "--attach", "--thread-id", "--from", "--draft"):
        assert omitted not in cmd


def test_execute_approval_card_send_mail_forwards_all_optional_flags(tmp_path: Path) -> None:
    long_cc = [f"cc{i}@example.com" for i in range(25)]  # > 300 chars combined; must not truncate
    expected_cc = ", ".join(long_cc)
    assert len(expected_cc) > 300

    res, cmd, _ = _run_staged_send_mail(
        tmp_path,
        {
            "to": ["alice@example.com", None, "  ", "bob@example.com"],
            "cc": [*long_cc, None, " "],
            "subject": "Project Attachments",
            "body": "Please review attached files.",
            "attachments": ["/tmp/spec.pdf", None, "  ", "/tmp/data.csv"],
            "thread_id": "thr-abc-123",
            "from_email": "zero@example.com",
            "is_draft": True,
        },
    )
    assert res["ok"] is True
    assert cmd[2:] == [
        "--to",
        "alice@example.com, bob@example.com",
        "--subject",
        "Project Attachments",
        "--body",
        "Please review attached files.",
        "--cc",
        expected_cc,
        "--attach",
        "/tmp/spec.pdf",
        "--attach",
        "/tmp/data.csv",
        "--thread-id",
        "thr-abc-123",
        "--from",
        "zero@example.com",
        "--draft",
    ]


def test_execute_approval_card_send_mail_aliases_single_attachment_and_body_fallback(tmp_path: Path) -> None:
    # Missing body falls back to text; string cc/attachments, threadId, from, and draft aliases work
    res_alias, cmd_alias, _ = _run_staged_send_mail(
        tmp_path / "case1",
        {
            "to": "alice@example.com",
            "cc": "carol@example.com",
            "subject": "Alias Check",
            "text": "Fallback text body",
            "attachments": "/tmp/single_report.pdf",
            "threadId": "thr-camel-456",
            "from": "sender@example.com",
            "draft": True,
        },
    )
    assert res_alias["ok"] is True
    assert cmd_alias[2:] == [
        "--to",
        "alice@example.com",
        "--subject",
        "Alias Check",
        "--body",
        "Fallback text body",
        "--cc",
        "carol@example.com",
        "--attach",
        "/tmp/single_report.pdf",
        "--thread-id",
        "thr-camel-456",
        "--from",
        "sender@example.com",
        "--draft",
    ]

    # Explicit empty body="" must NOT fall back to text; attach alias list/str works
    res_empty_body, cmd_empty_body, _ = _run_staged_send_mail(
        tmp_path / "case2",
        {
            "to": "alice@example.com",
            "subject": "Empty Body",
            "body": "",
            "text": "Should not be used",
            "attach": ["/tmp/one.txt", None, "/tmp/two.txt"],
        },
    )
    assert res_empty_body["ok"] is True
    assert cmd_empty_body[2:] == [
        "--to",
        "alice@example.com",
        "--subject",
        "Empty Body",
        "--body",
        "",
        "--attach",
        "/tmp/one.txt",
        "--attach",
        "/tmp/two.txt",
    ]

    # Single string attach alias is not iterated character-by-character; nonzero returncode reports failure
    res_fail, cmd_fail, _ = _run_staged_send_mail(
        tmp_path / "case3",
        {
            "to": "alice@example.com",
            "subject": "Failure Case",
            "attach": "/tmp/only_one.bin",
        },
        returncode=1,
        stderr="SMTP auth failed",
    )
    assert res_fail["ok"] is False
    assert res_fail["status"] == "failed"
    assert "send_mail failed: SMTP auth failed" in res_fail["receipt"]
    assert cmd_fail[2:] == [
        "--to",
        "alice@example.com",
        "--subject",
        "Failure Case",
        "--body",
        "",
        "--attach",
        "/tmp/only_one.bin",
    ]


def test_resolve_decision_approve_label_all_actions_and_edge_cases(tmp_path: Path) -> None:
    # 1. gmail.archive_threads with plural, singular, empty, string, top-level, and GateStore fallback
    assert (
        _resolve_decision_approve_label(
            "brief_proposal",
            {"action": "gmail.archive_threads", "args": {"thread_ids": ["t1", "t2", "t3", "t4", "t5"]}},
        )
        == "Archive 5 Threads"
    )
    assert (
        _resolve_decision_approve_label(
            "BRIEF_PROPOSAL",
            {"action": "gmail.archive_threads", "args": {"thread_ids": ["t1"]}},
        )
        == "Archive 1 Thread"
    )
    assert (
        _resolve_decision_approve_label(
            "brief_proposal",
            {"action": "gmail.archive_threads", "args": {"thread_ids": []}},
        )
        == "Archive Threads"
    )
    assert (
        _resolve_decision_approve_label(
            "brief_proposal",
            {"action": "gmail.archive_threads", "args": {"thread_ids": "t123456"}},
        )
        == "Archive Threads"
    )
    assert (
        _resolve_decision_approve_label(
            "brief_proposal",
            {"action": "gmail.archive_threads", "thread_ids": ("t1", "t2")},
        )
        == "Archive 2 Threads"
    )

    from tools.brief.gate import BriefGateStore

    state_dir = tmp_path / "brief_state"
    state_dir.mkdir(parents=True)
    gate_store = BriefGateStore(state_dir / "gate.db")
    gate_store.init_db()
    gate_store.insert_proposal(
        proposal_id="prop-gate-3",
        action="gmail.archive_threads",
        args_json=json.dumps({"thread_ids": ["a", "b", "c"]}),
        args_sha256="deadbeef",
        reason="Batch cleanup",
        from_session="intake/discord/brief",
        urgent=False,
        expires_at=time.time() + 3600,
        status="staged",
        source_path=str(tmp_path / "p.json"),
    )
    assert (
        _resolve_decision_approve_label(
            "brief_proposal",
            {"proposal_id": "prop-gate-3", "action": "gmail.archive_threads", "state_dir": str(state_dir)},
        )
        == "Archive 3 Threads"
    )

    # 2. Remaining BRIEF actions
    assert _resolve_decision_approve_label("brief_proposal", {"action": "gmail.archive_thread"}) == "Archive Thread"
    assert _resolve_decision_approve_label("brief_proposal", {"action": "gmail.create_draft"}) == "Save Draft"
    assert _resolve_decision_approve_label("brief_proposal", {"action": "calendar.create"}) == "Add to Calendar"
    assert _resolve_decision_approve_label("brief_proposal", {"action": "calendar.update"}) == "Update Event"

    # 3. Unknown action & non-brief handlers fallback to "Approve"
    assert _resolve_decision_approve_label("brief_proposal", {"action": "unknown.action"}) == "Approve"
    assert _resolve_decision_approve_label("brief_proposal", None) == "Approve"
    for handler in ("shell", "forge_enqueue", "send_mail", "docker_compose", ""):
        assert _resolve_decision_approve_label(handler, {"action": "gmail.create_draft"}) == "Approve"


def test_build_decision_card_components_and_post_rest_approve_label(tmp_path: Path) -> None:
    # Default label stays "Approve"
    default_rows = _build_decision_card_components("dec-default", "brief_proposal")
    assert default_rows[0]["components"][0]["label"] == "Approve"
    assert [b["label"] for b in default_rows[0]["components"]] == ["Approve", "Edit", "Dismiss"]
    assert all(not b.get("disabled") for b in default_rows[0]["components"])

    # Custom approve_label + disabled + 80-char cap
    custom_rows = _build_decision_card_components(
        "dec-custom",
        "brief_proposal",
        disabled=True,
        approve_label="Archive 5 Threads",
    )
    assert [b["label"] for b in custom_rows[0]["components"]] == ["Archive 5 Threads", "Edit", "Dismiss"]
    assert all(b["disabled"] is True for b in custom_rows[0]["components"])

    long_rows = _build_decision_card_components("dec-long", "brief_proposal", approve_label="X" * 100)
    assert len(long_rows[0]["components"][0]["label"]) == 80

    # _post_decision_card_rest parses payload and passes resolved approve_label
    db_file = tmp_path / "forge_post.db"
    init_forge_db(db_file)
    staged = stage_decision(
        category="brief",
        title="Save Reply Draft",
        summary="Stage a reply draft to Alice",
        handler_type="brief_proposal",
        payload={
            "proposal_id": "prop-draft-1",
            "action": "gmail.create_draft",
            "args": {"to": "alice@example.com", "subject": "Re: Hello", "body": "Sounds good!"},
        },
        channel_id=1574655816236269569,
        db_path=db_file,
    )
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"id": "9988776655"}
    with (
        patch("tools.forge._is_live_discord_blocked", return_value=False),
        patch("tools.forge.requests.post", return_value=mock_resp) as mock_post,
    ):
        msg_id = _post_decision_card_rest(staged["decision_id"], db_path=db_file, token="fake-token")

    assert msg_id == 9988776655
    posted_json = mock_post.call_args.kwargs["json"]
    buttons = posted_json["components"][0]["components"]
    assert [b["label"] for b in buttons] == ["Save Draft", "Edit", "Dismiss"]


def test_brief_proposal_plain_english_edit_modal_placeholders_and_guards(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    brief_state = tmp_path / "brief_state"

    archive_modal = BriefProposalPlainEnglishEditModal(
        "dec-arch",
        {"proposal_id": "prop-a1", "action": "gmail.archive_threads", "args": {"thread_ids": ["t1", "t2"]}},
        db_path=db_file,
    )
    draft_modal = BriefProposalPlainEnglishEditModal(
        "dec-draft",
        {"proposal_id": "prop-d1", "action": "gmail.create_draft", "args": {"to": "a@example.com", "subject": "S", "body": "B"}},
        db_path=db_file,
    )
    cal_modal = BriefProposalPlainEnglishEditModal(
        "dec-cal",
        {"proposal_id": "prop-c1", "action": "calendar.create", "args": {"summary": "Lunch"}},
        db_path=db_file,
    )
    fallback_modal = BriefProposalPlainEnglishEditModal(
        "dec-fb",
        {"proposal_id": "prop-f1", "action": "other.action"},
        db_path=db_file,
    )

    for m in (archive_modal, draft_modal, cal_modal, fallback_modal):
        assert len(m.title) <= 45
        assert "dec-" not in m.title
        assert len(m.children) == 1
        assert m.changes_input.label == "What would you like to change?"
        assert m.changes_input.style == discord.TextStyle.paragraph
        assert m.changes_input.required is True
        assert len(m.changes_input.placeholder or "") <= 100

    assert archive_modal.changes_input.placeholder != draft_modal.changes_input.placeholder
    assert draft_modal.changes_input.placeholder != cal_modal.changes_input.placeholder
    assert archive_modal.changes_input.placeholder != cal_modal.changes_input.placeholder

    staged = stage_decision(
        category="brief",
        title="Archive 2 Threads",
        summary="Archive marketing threads",
        handler_type="brief_proposal",
        payload={
            "proposal_id": "prop-guard-1",
            "action": "gmail.archive_threads",
            "args": {"thread_ids": ["t1", "t2"]},
            "state_dir": str(brief_state),
        },
        channel_id=1574655816236269569,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]
    wake_cb = AsyncMock()

    # Non-owner rejected
    modal_unauth = BriefProposalPlainEnglishEditModal(
        dec_id,
        {"proposal_id": "prop-guard-1", "action": "gmail.archive_threads", "state_dir": str(brief_state)},
        db_path=db_file,
        on_wake_callback=wake_cb,
    )
    unauth_interaction = _make_interaction(user_id=999999999)
    asyncio.run(modal_unauth.on_submit(unauth_interaction))
    unauth_interaction.response.send_message.assert_awaited_once()
    assert "Only the system owner" in unauth_interaction.response.send_message.call_args.args[0]
    wake_cb.assert_not_called()
    assert not (brief_state / "inbox.db").exists()

    # Blank input rejected ephemerally
    modal_blank = BriefProposalPlainEnglishEditModal(
        dec_id,
        {"proposal_id": "prop-guard-1", "action": "gmail.archive_threads", "state_dir": str(brief_state)},
        db_path=db_file,
        on_wake_callback=wake_cb,
    )
    modal_blank.changes_input._value = "  \n  "
    blank_interaction = _make_interaction()
    asyncio.run(modal_blank.on_submit(blank_interaction))
    blank_interaction.followup.send.assert_awaited_once()
    assert "what you would like to change" in blank_interaction.followup.send.call_args.args[0].lower()
    wake_cb.assert_not_called()
    assert not (brief_state / "inbox.db").exists()
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT status FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "pending"


def test_brief_proposal_plain_english_edit_modal_submit_enqueues_brief_queue(tmp_path: Path) -> None:
    from tools.brief.queue import BriefQueue

    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)
    brief_state = tmp_path / "brief_state"
    brief_memory = tmp_path / "brief_memory"
    payload = {
        "proposal_id": "prop-edit-123",
        "action": "gmail.archive_threads",
        "args": {"thread_ids": ["t1", "t2", "t3"]},
        "state_dir": str(brief_state),
        "memory_dir": str(brief_memory),
        "config_path": None,
    }
    staged = stage_decision(
        category="brief",
        title="Archive 3 Promotional Threads",
        summary="Archive 3 threads from Inbox.",
        handler_type="brief_proposal",
        payload=payload,
        channel_id=1574655816236269569,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]

    wake_cb = AsyncMock()
    modal = BriefProposalPlainEnglishEditModal(
        dec_id,
        payload,
        db_path=db_file,
        on_wake_callback=wake_cb,
        channel_id=1574655816236269569,
        title="Archive 3 Promotional Threads",
        summary="Archive 3 threads from Inbox.",
    )
    modal.changes_input._value = "Skip the school email (t2) and archive the rest."
    interaction = _make_interaction(user_id=OWNER_USER_ID, channel_id=1574655816236269569)

    asyncio.run(modal.on_submit(interaction))

    # BriefQueue enqueue succeeded -> on_wake_callback fallback not needed
    wake_cb.assert_not_called()

    # Decision updated atomically to edited_approved with exact receipt
    with get_db_connection(db_file) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (dec_id,)).fetchone()
        assert row["status"] == "edited_approved"
        assert row["receipt_text"] == "Revision requested — BRIEF is updating this proposal..."
        stored_payload = json.loads(row["payload_json"])
        assert stored_payload["requested_changes"] == "Skip the school email (t2) and archive the rest."

    # BriefQueue received trusted owner-initiated revision event
    queue = BriefQueue(brief_state / "inbox.db")
    ev = queue.claim_next_event()
    assert ev is not None
    assert ev["source"] == "discord"
    assert ev["target_tag"] == "intake/discord/brief"
    assert ev["trusted"] is True
    assert "prop-edit-123" in ev["body"]
    assert "gmail.archive_threads" in ev["body"]
    assert '"t2"' in ev["body"]
    assert "Skip the school email (t2) and archive the rest." in ev["body"]
    assert "supersedes_proposal_id" in ev["body"]

    # Discord card embed finalized with disabled buttons preserving resolved approve label
    assert interaction.message.edit.await_count >= 1
    final_kwargs = interaction.message.edit.call_args.kwargs
    assert "embed" in final_kwargs
    assert "Approved & Executed (Edited)" in (final_kwargs["embed"].footer.text or "")
    final_view = final_kwargs["view"]
    assert len(final_view.children) == 3
    assert final_view.children[0].label == "Archive 3 Threads"
    assert all(child.disabled is True for child in final_view.children)


def test_brief_proposal_plain_english_edit_modal_fallback_and_already_resolved(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_test.db"
    init_forge_db(db_file)

    # 1. Fallback to on_wake_callback when BriefQueue enqueue fails (e.g. missing state_dir/config_path)
    payload_no_state = {
        "proposal_id": "prop-fallback-1",
        "action": "calendar.create",
        "args": {"summary": "Dentist", "start": "2026-12-10T10:00:00-08:00", "end": "2026-12-10T11:00:00-08:00"},
    }
    staged = stage_decision(
        category="brief",
        title="Add Dentist Appointment",
        summary="Dentist at 10 AM",
        handler_type="brief_proposal",
        payload=payload_no_state,
        channel_id=1574655816236269569,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]
    wake_cb = AsyncMock()
    modal_fb = BriefProposalPlainEnglishEditModal(
        dec_id,
        payload_no_state,
        db_path=db_file,
        on_wake_callback=wake_cb,
        channel_id=1574655816236269569,
        title="Add Dentist Appointment",
        summary="Dentist at 10 AM",
    )
    modal_fb.changes_input._value = "Move to 3 PM PT."
    fb_interaction = _make_interaction(user_id=OWNER_USER_ID, channel_id=1574655816236269569)

    asyncio.run(modal_fb.on_submit(fb_interaction))

    wake_cb.assert_awaited_once()
    wake_prompt, target_cid, cb_dec_id = wake_cb.call_args.args
    assert cb_dec_id == dec_id
    assert target_cid == 1574655816236269569
    assert "prop-fallback-1" in wake_prompt
    assert "Move to 3 PM PT." in wake_prompt
    assert "supersedes_proposal_id" in wake_prompt

    # 2. Already resolved decision card must NOT enqueue into BriefQueue or call on_wake_callback
    brief_state = tmp_path / "brief_state_race"
    payload_race = {
        "proposal_id": "prop-race-1",
        "action": "gmail.create_draft",
        "args": {"to": "alice@example.com", "subject": "Hi", "body": "Hello"},
        "state_dir": str(brief_state),
    }
    staged_race = stage_decision(
        category="brief",
        title="Save Draft",
        summary="Draft to Alice",
        handler_type="brief_proposal",
        payload=payload_race,
        channel_id=1574655816236269569,
        db_path=db_file,
    )
    race_id = staged_race["decision_id"]
    with get_db_connection(db_file) as conn:
        conn.execute(
            "UPDATE forge_decisions SET status = 'dismissed', resolved_at = ? WHERE id = ?",
            (time.time(), race_id),
        )

    wake_cb_race = AsyncMock()
    modal_race = BriefProposalPlainEnglishEditModal(
        race_id,
        payload_race,
        db_path=db_file,
        on_wake_callback=wake_cb_race,
        channel_id=1574655816236269569,
    )
    modal_race.changes_input._value = "Make it shorter."
    race_interaction = _make_interaction(user_id=OWNER_USER_ID, channel_id=1574655816236269569)

    asyncio.run(modal_race.on_submit(race_interaction))

    wake_cb_race.assert_not_called()
    assert not (brief_state / "inbox.db").exists()
    race_interaction.followup.send.assert_awaited_once()
    assert "already been resolved" in race_interaction.followup.send.call_args.args[0]
