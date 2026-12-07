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


def _write_brief_test_config(
    tmp_path: Path,
    *,
    kill_switch: bool = False,
) -> tuple[Path, Path, Path]:
    state_dir = tmp_path / "brief_state"
    memory_dir = tmp_path / "brief_memory"
    state_dir.mkdir(parents=True, exist_ok=True)
    memory_dir.mkdir(parents=True, exist_ok=True)
    if kill_switch:
        (state_dir / "kill_switch.flag").write_text("paused\n", encoding="utf-8")
    cfg_path = memory_dir / "config.toml"
    cfg_path.write_text(
        '[channel]\nchannel_id = 1574655816236269569\n\n[owner]\nallowlisted_emails = ["owner@example.com"]\n',
        encoding="utf-8",
    )
    return cfg_path, state_dir, memory_dir


def _make_brief_next_interaction(
    custom_id: str,
    *,
    user_id: int | None = None,
    interaction_id: int | str = 8800112233,
    components: list | None = None,
    embed_title: str = "Morning Digest",
    embed_desc: str = "5 unread threads need triage.",
    content: str = "",
) -> MagicMock:
    interaction = MagicMock()
    interaction.id = interaction_id
    interaction.type = discord.InteractionType.component
    interaction.data = {"custom_id": custom_id}
    interaction.user = MagicMock()
    interaction.user.id = bridge.OWNER_USER_ID if user_id is None else user_id
    interaction.channel_id = 1574655816236269569
    interaction.message = MagicMock()
    interaction.message.components = [] if components is None else components
    embed = MagicMock()
    embed.title = embed_title
    embed.description = embed_desc
    interaction.message.embeds = [embed] if (embed_title or embed_desc) else []
    interaction.message.content = content
    interaction.message.edit = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def test_parse_brief_next_custom_id_validates_format() -> None:
    from tools.bridge_handlers import parse_brief_next_custom_id

    assert parse_brief_next_custom_id("brief_next:0:abc12345") == (0, "abc12345")
    assert parse_brief_next_custom_id("brief_next:14:n_o-nCe9") == (14, "n_o-nCe9")

    invalid_ids = [
        "",
        "brief_fyi:archive:t123",
        "brief_next:0",
        "brief_next:0:abc:extra",
        "brief_next:-1:abc123",
        "brief_next:abc:abc123",
        "brief_next:²:abc123",
        "brief_next:0:",
        "brief_next:0:" + ("a" * 33),
        "brief_next:0:bad!nonce",
    ]
    for bad in invalid_ids:
        assert parse_brief_next_custom_id(bad) is None
    assert parse_brief_next_custom_id(None) is None  # type: ignore[arg-type]


def test_find_clicked_brief_button_label_supports_objects_and_dicts() -> None:
    from discord.components import _component_factory

    from tools.bridge_handlers import _find_clicked_brief_button_label

    row_obj = _component_factory(
        {
            "type": 1,
            "components": [
                {"type": 2, "style": 5, "label": "Open in Gmail", "url": "https://mail.google.com/mail/u/0/#all/t1"},
                {"type": 2, "style": 2, "label": "Draft Reply to Principal", "custom_id": "brief_next:0:deadbeef"},
            ],
        }
    )
    msg_obj = type("Msg", (), {"components": [row_obj]})()
    assert _find_clicked_brief_button_label(msg_obj, "brief_next:0:deadbeef") == "Draft Reply to Principal"
    assert _find_clicked_brief_button_label(msg_obj, "brief_next:1:deadbeef") == ""

    msg_dict = type(
        "Msg",
        (),
        {
            "components": [
                {
                    "type": 1,
                    "components": [
                        {"type": 2, "style": 2, "label": "Check Friday Availability", "custom_id": "brief_next:1:cafebabe"}
                    ],
                }
            ]
        },
    )()
    assert _find_clicked_brief_button_label(msg_dict, "brief_next:1:cafebabe") == "Check Friday Availability"
    assert _find_clicked_brief_button_label(None, "brief_next:1:cafebabe") == ""


def test_handle_brief_next_step_rejects_non_owner_before_defer_or_mutation(tmp_path: Path) -> None:
    from discord.components import _component_factory

    from tools.bridge_handlers import handle_brief_next_step_button_interaction

    cfg_path, state_dir, memory_dir = _write_brief_test_config(tmp_path)
    row = _component_factory(
        {
            "type": 1,
            "components": [
                {"type": 2, "style": 2, "label": "Archive 5 Threads", "custom_id": "brief_next:0:abc12345"},
            ],
        }
    )
    interaction = _make_brief_next_interaction(
        "brief_next:0:abc12345",
        user_id=bridge.OWNER_USER_ID + 1,
        components=[row],
    )

    result = asyncio.run(
        handle_brief_next_step_button_interaction(
            interaction,
            None,
            brief_config_path=cfg_path,
            brief_state_dir=state_dir,
            brief_memory_dir=memory_dir,
            brief_secrets_path=None,
        )
    )

    assert result == {"ok": False, "error": "unauthorized"}
    interaction.response.defer.assert_not_awaited()
    interaction.edit_original_response.assert_not_awaited()
    interaction.message.edit.assert_not_awaited()
    interaction.response.send_message.assert_awaited_once()
    assert interaction.response.send_message.call_args.kwargs.get("ephemeral") is True


def test_handle_brief_next_step_disables_clicked_button_and_enqueues_brief_event(tmp_path: Path) -> None:
    from discord.components import _component_factory

    from tools.bridge_handlers import handle_brief_next_step_button_interaction
    from tools.brief.config import BriefConfig
    from tools.brief.queue import BriefQueue

    cfg_path, state_dir, memory_dir = _write_brief_test_config(tmp_path)
    row = _component_factory(
        {
            "type": 1,
            "components": [
                {"type": 2, "style": 5, "label": "Open in Gmail", "url": "https://mail.google.com/mail/u/0/#all/t999"},
                {"type": 2, "style": 2, "label": "Archive 5 Newsletter Threads", "custom_id": "brief_next:0:abc12345"},
                {"type": 2, "style": 2, "label": "Keep in Inbox", "custom_id": "brief_next:1:abc12345"},
            ],
        }
    )
    interaction = _make_brief_next_interaction(
        "brief_next:0:abc12345",
        interaction_id=99001122,
        components=[row],
        embed_title="Inbox Triage Digest",
        embed_desc="5 school & community newsletters ready to archive.",
    )

    result = asyncio.run(
        handle_brief_next_step_button_interaction(
            interaction,
            None,
            brief_config_path=cfg_path,
            brief_state_dir=state_dir,
            brief_memory_dir=memory_dir,
            brief_secrets_path=None,
        )
    )

    assert result["ok"] is True
    assert result["index"] == 0
    assert result["nonce"] == "abc12345"
    assert result["label"] == "Archive 5 Newsletter Threads"
    assert result["external_id"] == "brief_next:0:abc12345:99001122"

    interaction.response.defer.assert_awaited_once()
    interaction.edit_original_response.assert_awaited_once()
    edited_view = interaction.edit_original_response.call_args.kwargs["view"]
    children = list(edited_view.children)
    assert children[0].label == "Open in Gmail"
    assert children[0].disabled is False
    assert children[1].label == "✓ Archive 5 Newsletter Threads"
    assert children[1].disabled is True
    assert children[2].label == "Keep in Inbox"
    assert children[2].disabled is False

    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.args[0] == "Sent to BRIEF: Archive 5 Newsletter Threads"
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True

    cfg = BriefConfig.load(
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=None,
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    claimed = queue.claim_next_event()
    assert claimed is not None
    assert claimed["source"] == "discord"
    assert claimed["target_tag"] == "intake/discord/brief"
    assert claimed["trusted"] is True
    assert claimed["external_id"] == "brief_next:0:abc12345:99001122"
    assert "[NEXT-STEP BUTTON CLICKED]: Archive 5 Newsletter Threads" in claimed["body"]
    assert "[ORIGINAL BRIEF CARD CONTEXT]:\nInbox Triage Digest\n5 school & community newsletters ready to archive." in claimed["body"]


def test_handle_brief_next_step_respects_kill_switch(tmp_path: Path) -> None:
    from tools.bridge_handlers import handle_brief_next_step_button_interaction

    cfg_path, state_dir, memory_dir = _write_brief_test_config(tmp_path, kill_switch=True)
    interaction = _make_brief_next_interaction("brief_next:0:abc12345")

    result = asyncio.run(
        handle_brief_next_step_button_interaction(
            interaction,
            None,
            brief_config_path=cfg_path,
            brief_state_dir=state_dir,
            brief_memory_dir=memory_dir,
            brief_secrets_path=None,
        )
    )

    assert result["ok"] is False
    assert result["error"] == "kill_switch_active"
    interaction.edit_original_response.assert_not_awaited()
    interaction.followup.send.assert_awaited_once()
    assert "kill switch" in interaction.followup.send.call_args.args[0].lower()


def test_bridge_on_button_interaction_routes_and_gates_brief_next() -> None:
    non_owner_interaction = _make_brief_next_interaction(
        "brief_next:0:abc12345",
        user_id=bridge.OWNER_USER_ID + 99,
    )
    with patch.object(bridge, "handle_brief_next_step_button_interaction", AsyncMock()) as mock_handler:
        asyncio.run(bridge.on_button_interaction(non_owner_interaction))
        mock_handler.assert_not_awaited()
        non_owner_interaction.response.send_message.assert_awaited_once()
        assert non_owner_interaction.response.send_message.call_args.kwargs.get("ephemeral") is True

    owner_interaction = _make_brief_next_interaction("brief_next:0:abc12345")
    with patch.object(bridge, "handle_brief_next_step_button_interaction", AsyncMock()) as mock_handler:
        asyncio.run(bridge.on_button_interaction(owner_interaction))
        mock_handler.assert_awaited_once_with(owner_interaction, bridge.bot)
