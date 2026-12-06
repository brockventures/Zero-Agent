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
    ForgePlanEditModal,
    _build_plan_revision_wake_prompt,
    _format_modal_label,
    _load_plan_chunks_from_payload,
    _summarize_chunk_for_edit_modal,
    evaluate_plan_approval_gate,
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
