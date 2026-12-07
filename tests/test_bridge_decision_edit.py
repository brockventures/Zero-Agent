"""Unit tests for Decision Card plain-English edit modal routing and wake dispatch in tools/bridge.py."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools import bridge, forge


def _make_edit_interaction(
    decision_id: str,
    *,
    user_id: int | None = None,
    channel_id: int | None = 987654321,
) -> MagicMock:
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.data = {"custom_id": f"forge_edit:{decision_id}"}
    interaction.user = MagicMock()
    interaction.user.id = bridge.OWNER_USER_ID if user_id is None else user_id
    interaction.channel_id = channel_id
    interaction.channel = MagicMock()
    interaction.channel.id = channel_id
    interaction.message = MagicMock()
    interaction.message.components = []
    interaction.message.edit = AsyncMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_modal = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _write_sample_plan(tmp_path: Path) -> Path:
    plan_path = tmp_path / "sample_plan.json"
    plan_data = {
        "title": "Sample Plain-English Plan",
        "repo": "/workspace",
        "origin_channel_id": "1542081375287640084",
        "chunks": [
            {
                "title": "Update Bridge Handler",
                "instructions": "Wire the plain-English edit modal factory.",
                "target_files": ["tools/bridge.py"],
            },
            {
                "title": "Add Bridge Unit Tests",
                "instructions": "Verify modal routing and wake deduplication.",
                "target_files": ["tests/test_bridge_decision_edit.py"],
            },
        ],
    }
    plan_path.write_text(json.dumps(plan_data, indent=2), encoding="utf-8")
    return plan_path


def test_forge_edit_pending_forge_enqueue_opens_plan_modal_with_wake_callback(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_bridge_test.db"
    forge.init_forge_db(db_file)
    plan_path = _write_sample_plan(tmp_path)

    staged = forge.stage_decision(
        category="forge",
        title="Sample Plain-English Plan",
        summary="Stage 2-step FORGE plan",
        handler_type="forge_enqueue",
        payload={"plan_file": str(plan_path), "title": "Sample Plain-English Plan", "chunk_count": 2},
        channel_id=1542081375287640084,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]
    interaction = _make_edit_interaction(dec_id, channel_id=111222333)

    with patch.object(forge, "FORGE_DB_PATH", db_file):
        asyncio.run(bridge.on_button_interaction(interaction))

    interaction.response.send_modal.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    modal = interaction.response.send_modal.call_args.args[0]
    assert isinstance(modal, forge.ForgePlanEditModal)
    assert modal.decision_id == dec_id
    assert modal.on_wake_callback is bridge._dispatch_decision_edit_wake
    assert modal.channel_id == 1542081375287640084
    assert modal.card_title == "Sample Plain-English Plan"
    assert modal.card_summary.startswith("Stage 2-step FORGE plan")
    assert len(modal.step_inputs) == 2


def test_forge_edit_pending_shell_opens_plain_english_revision_modal_with_channel_fallback(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "forge_bridge_test.db"
    forge.init_forge_db(db_file)

    staged = forge.stage_decision(
        category="ops",
        title="Restart Service",
        summary="Run safe service restart",
        handler_type="shell",
        payload={"command": "echo restart"},
        channel_id=0,
        db_path=db_file,
    )
    dec_id = staged["decision_id"]
    with forge.get_db_connection(db_file) as conn:
        conn.execute("UPDATE forge_decisions SET channel_id = 0 WHERE id = ?", (dec_id,))
    interaction = _make_edit_interaction(dec_id, channel_id=555666777)

    with patch.object(forge, "FORGE_DB_PATH", db_file):
        asyncio.run(bridge.on_button_interaction(interaction))

    interaction.response.send_modal.assert_awaited_once()
    modal = interaction.response.send_modal.call_args.args[0]
    assert isinstance(modal, forge.PlainEnglishRevisionModal)
    assert modal.decision_id == dec_id
    assert modal.handler_type == "shell"
    assert modal.on_wake_callback is bridge._dispatch_decision_edit_wake
    assert modal.channel_id == 555666777
    assert modal.card_title == "Restart Service"
    assert "Run safe service restart" in modal.card_summary


def test_forge_edit_non_dict_or_corrupt_payload_defaults_to_empty_dict(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_bridge_test.db"
    forge.init_forge_db(db_file)
    dec_id = "dec-corrupt-json"
    now = time.time()
    with forge.get_db_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json,
                channel_id, status, expires_at, created_at
            ) VALUES (?, 'ops', 'Broken Payload', 'Corrupt JSON check', 'shell', '{bad json', 424242, 'pending', ?, ?)
            """,
            (dec_id, now + 3600, now),
        )

    interaction = _make_edit_interaction(dec_id, channel_id=999000)
    with patch.object(forge, "FORGE_DB_PATH", db_file):
        asyncio.run(bridge.on_button_interaction(interaction))

    interaction.response.send_modal.assert_awaited_once()
    modal = interaction.response.send_modal.call_args.args[0]
    assert isinstance(modal, forge.PlainEnglishRevisionModal)
    assert modal.current_payload == {}
    assert modal.channel_id == 424242


def test_forge_edit_resolved_or_missing_card_sends_ephemeral_warning(tmp_path: Path) -> None:
    db_file = tmp_path / "forge_bridge_test.db"
    forge.init_forge_db(db_file)

    for status in ("approved", "dismissed", "edited_approved"):
        staged = forge.stage_decision(
            category="ops",
            title=f"Card {status}",
            summary="Already resolved",
            handler_type="shell",
            payload={"command": "echo ok"},
            channel_id=1542081375287640084,
            db_path=db_file,
        )
        dec_id = staged["decision_id"]
        with forge.get_db_connection(db_file) as conn:
            conn.execute(
                "UPDATE forge_decisions SET status = ?, resolved_at = ? WHERE id = ?",
                (status, time.time(), dec_id),
            )

        interaction = _make_edit_interaction(dec_id)
        with patch.object(forge, "FORGE_DB_PATH", db_file):
            asyncio.run(bridge.on_button_interaction(interaction))

        interaction.response.send_modal.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        msg_text = interaction.response.send_message.call_args.args[0]
        assert msg_text == f"⚠️ This Decision Card is already {status}."
        assert interaction.response.send_message.call_args.kwargs.get("ephemeral") is True

    missing_interaction = _make_edit_interaction("dec-does-not-exist")
    with patch.object(forge, "FORGE_DB_PATH", db_file):
        asyncio.run(bridge.on_button_interaction(missing_interaction))

    missing_interaction.response.send_modal.assert_not_awaited()
    missing_interaction.response.send_message.assert_awaited_once()
    assert missing_interaction.response.send_message.call_args.args[0] == "⚠️ Decision Card not found."
    assert missing_interaction.response.send_message.call_args.kwargs.get("ephemeral") is True


def test_dispatch_decision_edit_wake_deduplicates_evicts_and_retries_on_error() -> None:
    original_wakes = dict(bridge._DISPATCHED_DECISION_WAKES)
    bridge._DISPATCHED_DECISION_WAKES.clear()
    try:
        mock_dispatch = AsyncMock()
        with patch.object(bridge, "_dispatch_scheduled", mock_dispatch):
            asyncio.run(bridge._dispatch_decision_edit_wake("Recompile and launch", 1542081375287640084, "dec-101"))
            asyncio.run(bridge._dispatch_decision_edit_wake("Recompile and launch", 1542081375287640084, "dec-101"))

        mock_dispatch.assert_awaited_once_with(
            prompt="Recompile and launch",
            job_name="Decision Card Edit Launch (dec-101)",
            channel_id=1542081375287640084,
            job_id="dec-wake-edit-dec-101",
        )
        assert "dec-wake-edit-dec-101" in bridge._DISPATCHED_DECISION_WAKES

        # Transient dispatch failure must pop dedup key so retry succeeds
        failing_then_ok = AsyncMock(side_effect=[RuntimeError("transient failure"), None])
        with patch.object(bridge, "_dispatch_scheduled", failing_then_ok):
            asyncio.run(bridge._dispatch_decision_edit_wake("Retry prompt", 12345, "dec-err"))
            assert "dec-wake-edit-dec-err" not in bridge._DISPATCHED_DECISION_WAKES
            asyncio.run(bridge._dispatch_decision_edit_wake("Retry prompt", 12345, "dec-err"))
            assert "dec-wake-edit-dec-err" in bridge._DISPATCHED_DECISION_WAKES
        assert failing_then_ok.await_count == 2

        # Cap eviction removes oldest entries while preserving capacity bound
        bridge._DISPATCHED_DECISION_WAKES.clear()
        with (
            patch.object(bridge, "_DECISION_WAKE_DEDUP_CAP", 2),
            patch.object(bridge, "_dispatch_scheduled", AsyncMock()),
        ):
            asyncio.run(bridge._dispatch_decision_edit_wake("p1", 100, "d1"))
            asyncio.run(bridge._dispatch_decision_edit_wake("p2", 100, "d2"))
            asyncio.run(bridge._dispatch_decision_edit_wake("p3", 100, "d3"))
            assert list(bridge._DISPATCHED_DECISION_WAKES.keys()) == [
                "dec-wake-edit-d2",
                "dec-wake-edit-d3",
            ]
    finally:
        bridge._DISPATCHED_DECISION_WAKES.clear()
        bridge._DISPATCHED_DECISION_WAKES.update(original_wakes)
