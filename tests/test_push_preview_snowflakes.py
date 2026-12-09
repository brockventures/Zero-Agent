"""Unit tests verifying live snowflake resolution across all two-step push preview call sites."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
while "/workspace" in sys.path:
    sys.path.remove("/workspace")
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

import tools.bridge_checklist as bc
import tools.bridge_formatting as bf
import tools.bridge_pipeline as bp
import tools.bridge_scheduler as bshed
import tools.bridge_state as bs
import tools.channel_history as ch
import tools.forge as forge_mod
import tools.outbox as outbox_mod


def _make_discord_context():
    """Build lightweight guild/bot test doubles using RFC 5737-safe synthetic IDs."""
    channels = {
        900000000000000001: SimpleNamespace(id=900000000000000001, name="forge"),
        900000000000000002: SimpleNamespace(id=900000000000000002, name="zero-ops"),
    }
    members = {
        900000000000000011: SimpleNamespace(id=900000000000000011, display_name="Operator", name="operator"),
    }
    bot_users = {
        900000000000000022: SimpleNamespace(id=900000000000000022, display_name="HelperBot", name="helperbot"),
    }
    roles = {
        900000000000000033: SimpleNamespace(id=900000000000000033, name="Maintainers"),
    }

    guild = SimpleNamespace(
        get_channel_or_thread=lambda cid: channels.get(cid),
        get_channel=lambda cid: channels.get(cid),
        get_member=lambda uid: members.get(uid),
        get_role=lambda rid: roles.get(rid),
    )
    bot = SimpleNamespace(
        get_channel=lambda cid: channels.get(cid),
        get_user=lambda uid: bot_users.get(uid),
    )
    return guild, bot


class TestAsyncPushPreviewSnowflakes(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_send_with_push_preview_resolves_and_restores_snowflakes(self):
        guild, bot = _make_discord_context()
        state = SimpleNamespace(_get_client=lambda: bot)

        sent_msg = AsyncMock()
        edited_msg = AsyncMock()
        sent_msg.edit = AsyncMock(return_value=edited_msg)

        channel = AsyncMock()
        channel.id = 900000000000000002
        channel.name = "zero-ops"
        channel.guild = guild
        channel._state = state
        channel.send = AsyncMock(return_value=sent_msg)

        rich_content = (
            "## **Status**\n"
            "Ping <@!900000000000000011> and <@900000000000000022> "
            "in <#900000000000000001> for <@&900000000000000033> (fallback <#900000000000000099>)"
        )

        res = await bshed._send_with_push_preview(channel, rich_content)

        self.assertIs(res, edited_msg)
        initial_text = channel.send.call_args.args[0]
        self.assertNotIn("<#", initial_text)
        self.assertNotIn("<@", initial_text)
        self.assertIn("#forge", initial_text)
        self.assertIn("@Operator", initial_text)
        self.assertIn("@HelperBot", initial_text)
        self.assertIn("@Maintainers", initial_text)
        self.assertIn("#channel", initial_text)

        sent_msg.edit.assert_awaited_once_with(content=rich_content)

    async def test_scheduler_send_with_push_preview_banana_stand_untouched_and_asyncmock_safe(self):
        banana_ch = AsyncMock()
        banana_ch.id = bshed.BANANA_STAND_CHANNEL_ID
        banana_ch.name = "the-banana-stand"

        raw_msg = "## Handoff to <@900000000000000011> in <#900000000000000001>"
        await bshed._send_with_push_preview(banana_ch, raw_msg)
        banana_ch.send.assert_awaited_once_with(raw_msg)
        banana_ch.send.return_value.edit.assert_not_called()

        # Plain AsyncMock channel (where _state._get_client is itself an AsyncMock coroutine) must not warn
        plain_ch = AsyncMock()
        plain_ch.id = 900000000000000002
        plain_ch.name = "zero-ops"
        plain_ch.guild = SimpleNamespace()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            await bshed._send_with_push_preview(plain_ch, "**Update** for <#900000000000000099>")
        unawaited = [w for w in caught if "was never awaited" in str(w.message)]
        self.assertEqual(unawaited, [])

    async def test_pipeline_deliver_turn_output_resolves_and_restores_snowflakes(self):
        guild, bot = _make_discord_context()
        state = SimpleNamespace(_get_client=lambda: bot)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            target_ch = SimpleNamespace(
                id=bs.TARGET_CHANNEL_ID,
                name="zero-chat",
                guild=guild,
                _state=state,
                send=AsyncMock(),
            )
            sent_msg = AsyncMock()
            edited_msg = AsyncMock()
            sent_msg.edit = AsyncMock(return_value=edited_msg)

            reply_target = AsyncMock()
            reply_target.channel = target_ch
            reply_target.guild = guild
            reply_target.id = 900000000000000500
            reply_target.reply = AsyncMock(return_value=sent_msg)

            output_text = (
                "## **Alert**\n"
                "Check <#900000000000000001> with <@900000000000000011> and <@900000000000000022>"
            )

            with (
                patch.object(bs, "DATA_DIR", tmp_path),
                patch.object(bs, "SESSION_METADATA_FILE", tmp_path / "session_meta.json"),
                patch.object(ch, "CHANNEL_WATERMARKS_FILE", tmp_path / "watermarks.json"),
                patch.object(bp, "find_new_artifacts", return_value=[]),
                patch.object(bp, "sync_credentials", return_value=None),
                patch.object(bp, "increment_bot_messages", return_value=None),
                patch.object(bp, "increment_gif_turn", return_value=1),
            ):
                delivered = await bp.deliver_turn_output(
                    output_text=output_text,
                    status_msg=None,
                    reply_target=reply_target,
                    mode="home",
                    channel_id=bs.TARGET_CHANNEL_ID,
                    conv_id="conv-snowflakes",
                    turn_start_time=time.time(),
                    bot=None,
                )

            self.assertEqual(len(delivered), 1)
            initial_post = reply_target.reply.call_args.args[0]
            self.assertNotIn("<#", initial_post)
            self.assertNotIn("<@", initial_post)
            self.assertIn("#forge", initial_post)
            self.assertIn("@Operator", initial_post)
            self.assertIn("@HelperBot", initial_post)

            edited_content = sent_msg.edit.call_args.kwargs["content"]
            self.assertIn("<#900000000000000001>", edited_content)
            self.assertIn("<@900000000000000011>", edited_content)
            self.assertIn("<@900000000000000022>", edited_content)

    async def test_checklist_push_preview_resolves_snowflakes_and_restores_v2_card(self):
        guild, bot = _make_discord_context()
        state = SimpleNamespace(_get_client=lambda: bot)

        tracker = bc.ChecklistTracker(turn_start_time=100.0)
        tracker.apply_steps(
            [
                {
                    "title": "## Fix **<#900000000000000001>** for <@900000000000000011> & <@&900000000000000033>",
                    "status": "in_progress",
                },
                {"title": "Verify <@900000000000000099>", "status": "pending"},
            ]
        )
        direct_preview = bc.build_checklist_push_preview(tracker, guild=guild, bot=bot)
        self.assertEqual(
            direct_preview,
            "Working on: Fix #forge for @Operator & @Maintainers (2 steps)",
        )

        events: list[tuple[str, tuple, dict]] = []
        preview_msg = MagicMock()

        async def _edit(*args, **kwargs):
            events.append(("edit", args, kwargs))

        preview_msg.edit = AsyncMock(side_effect=_edit)

        target_channel = SimpleNamespace(id=900000000000000002, guild=guild, _state=state)
        target = MagicMock()
        target.channel = target_channel
        target.guild = guild

        async def _reply(*args, **kwargs):
            events.append(("reply", args, kwargs))
            return preview_msg

        target.reply = AsyncMock(side_effect=_reply)

        ctrl = bc.ChecklistCardController(title="Checklist", turn_start_time=100.0, tick_interval=None)
        ctrl.tracker = tracker
        updated, _ = await ctrl.sync_card(target, now=101.0)
        self.assertTrue(updated)
        self.assertEqual([ev[0] for ev in events], ["reply", "edit"])

        posted_preview = events[0][1][0]
        self.assertEqual(
            posted_preview,
            "Working on: Fix #forge for @Operator & @Maintainers (2 steps)",
        )
        self.assertNotIn("<#", posted_preview)
        self.assertNotIn("<@", posted_preview)

        edit_kwargs = events[1][2]
        self.assertIsNone(edit_kwargs["content"])
        view = edit_kwargs["view"]
        self.assertIsInstance(view, discord.ui.LayoutView)
        rendered_texts = [
            item.content
            for item in view.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        ]
        joined = "\n".join(rendered_texts)
        self.assertIn("<#900000000000000001>", joined)
        self.assertIn("<@900000000000000011>", joined)
        self.assertIn("<@&900000000000000033>", joined)


def test_forge_push_preview_helpers_and_post_resolve_and_restore_snowflakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    card_preview = forge_mod._build_forge_card_push_preview(
        "FORGE Build",
        f"## **Sync** <#{forge_mod.FORGE_CHANNEL_ID}> & <#{forge_mod.ZERO_OPS_CHANNEL_ID}> for <@900000000000000099>",
    )
    assert card_preview == "FORGE Build: Sync #forge & #zero-ops for @user"

    v2_payload = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "content": "",
        "embeds": [],
        "components": [
            {
                "type": 17,
                "accent_color": 0x7AA2F7,
                "components": [
                    {
                        "type": 10,
                        "content": (
                            f"## **Deploy** <#{forge_mod.ZERO_OPS_CHANNEL_ID}> "
                            "for <@900000000000000011> (<#900000000000000099>)"
                        ),
                    }
                ],
            }
        ],
    }
    extracted = forge_mod._extract_v2_push_preview(
        v2_payload,
        user_names={900000000000000011: "Operator"},
    )
    assert extracted == "Deploy #zero-ops for @Operator (#channel)"

    db_path = tmp_path / "forge_snowflakes.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)

    posts: list[dict] = []
    patches: list[dict] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    monkeypatch.setattr(
        forge_mod.requests,
        "post",
        lambda url, headers=None, json=None, timeout=10: (posts.append(dict(json or {})), _Resp(200, {"id": "777"}))[1],
    )
    monkeypatch.setattr(
        forge_mod.requests,
        "patch",
        lambda url, headers=None, json=None, timeout=10: (patches.append(dict(json or {})), _Resp(200, {}))[1],
    )

    msg_id = forge_mod._post_forge_channel_message(
        v2_payload,
        forge_mod.FORGE_CHANNEL_ID,
        token="bot-tok",
        db_path=db_path,
        user_names={900000000000000011: "Operator"},
    )
    assert msg_id == 777
    assert len(posts) == 1
    assert len(patches) == 1

    assert posts[0]["content"] == "Deploy #zero-ops for @Operator (#channel)"
    assert "<#" not in posts[0]["content"]
    assert "<@" not in posts[0]["content"]

    patched_text = patches[0]["components"][0]["components"][0]["content"]
    assert f"<#{forge_mod.ZERO_OPS_CHANNEL_ID}>" in patched_text
    assert "<@900000000000000011>" in patched_text
    assert "<#900000000000000099>" in patched_text


def test_forge_build_and_job_widgets_resolve_snowflakes_in_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "forge_widget_snowflakes.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "bot-tok")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)
    monkeypatch.setattr(forge_mod, "_resolve_agent_avatar_url", lambda *a, **kw: None)

    posts: list[dict] = []
    patches: list[dict] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    monkeypatch.setattr(
        forge_mod.requests,
        "post",
        lambda url, headers=None, json=None, timeout=10: (posts.append(dict(json or {})), _Resp(200, {"id": str(800 + len(posts))}))[1],
    )
    monkeypatch.setattr(
        forge_mod.requests,
        "patch",
        lambda url, headers=None, json=None, timeout=10: (patches.append(dict(json or {})), _Resp(200, {}))[1],
    )

    build_id = "fg-snowflake-build"
    now = time.time()
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, origin_channel_id,
                forge_message_id, status, created_at, updated_at
            ) VALUES (?, ?, 'test objective', '/workspace', 2, ?, NULL, 'queued', ?, ?)
            """,
            (
                build_id,
                f"Fix <#{forge_mod.FORGE_CHANNEL_ID}> for <@900000000000000099>",
                forge_mod.ZERO_OPS_CHANNEL_ID,
                now,
                now,
            ),
        )

    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) == 801
    assert posts[0]["content"] == "FORGE Build: Fix #forge for @user"
    assert "<#" not in posts[0]["content"]
    assert "<@" not in posts[0]["content"]

    task_id = "dt-snowflake-job"
    forge_mod._write_job_meta(
        task_id,
        {
            "task_id": task_id,
            "name": "Sync <#900000000000000777> with <@900000000000000099>",
            "command": "echo ok",
            "channel": "custom-ops",
            "channel_id": 900000000000000777,
            "cwd": "/workspace",
            "status": "running",
            "start_time": now - 3.0,
        },
        db_path=db_path,
    )
    assert forge_mod.post_or_update_job_widget(task_id, db_path=db_path) == 802
    assert posts[1]["content"] == "Background Job: Sync #custom-ops with @user"
    assert "<#" not in posts[1]["content"]
    assert "<@" not in posts[1]["content"]


def test_is_crab_cavern_channel_and_should_skip_push_preview():
    r_residentagents_id = 1562544598423965856
    lounge_id = 1534452820995080192
    debug_huddle_id = 1549555629222404096

    assert bs.is_crab_cavern_channel(channel_id=r_residentagents_id) is True
    assert bs.is_crab_cavern_channel(channel_id=str(lounge_id)) is True
    assert bs.is_crab_cavern_channel(channel_id=debug_huddle_id) is True
    assert bs.is_crab_cavern_channel(SimpleNamespace(id=r_residentagents_id)) is True
    assert bs.is_crab_cavern_channel(SimpleNamespace(id=900000000000000801, parent_id=lounge_id)) is True
    assert bs.is_crab_cavern_channel(
        SimpleNamespace(
            id=900000000000000802,
            guild=SimpleNamespace(id=bs.CRAB_CAVERN_GUILD_ID),
        )
    ) is True
    assert bs.is_crab_cavern_channel(guild_id=bs.CRAB_CAVERN_GUILD_ID) is True
    assert bs.is_crab_cavern_channel(channel_id=bs.TARGET_CHANNEL_ID) is False
    assert bs.is_crab_cavern_channel(
        SimpleNamespace(
            id=900000000000000002,
            guild=SimpleNamespace(id=bs.BROCK_GUILD_ID),
        )
    ) is False

    # AsyncMock / SimpleNamespace without matching IDs must return False without warnings
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        assert bs.is_crab_cavern_channel(AsyncMock()) is False
        assert bs.is_crab_cavern_channel(SimpleNamespace()) is False
    assert [w for w in caught if "was never awaited" in str(w.message)] == []

    # should_skip_push_preview checks both Crab Cavern membership AND presence of snowflakes
    assert bf.should_skip_push_preview(
        "Ping <@900000000000000011>",
        channel_id=r_residentagents_id,
    ) is True
    assert bf.should_skip_push_preview(
        "Ping <@!900000000000000011>",
        channel_id=lounge_id,
    ) is True
    assert bf.should_skip_push_preview(
        "Role <@&900000000000000033>",
        channel=SimpleNamespace(id=900000000000000803, parent_id=r_residentagents_id),
    ) is True
    assert bf.should_skip_push_preview(
        "See <#900000000000000001>",
        channel=SimpleNamespace(id=900000000000000804),
        guild=SimpleNamespace(id=bs.CRAB_CAVERN_GUILD_ID),
    ) is True
    assert bf.should_skip_push_preview(
        "**Plain markdown update** without mentions",
        channel_id=r_residentagents_id,
    ) is False
    assert bf.should_skip_push_preview(
        "Ping <@900000000000000011> in <#900000000000000001>",
        channel_id=bs.TARGET_CHANNEL_ID,
        guild=SimpleNamespace(id=bs.BROCK_GUILD_ID),
    ) is False


class TestCrabCavernSkipPushPreview(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_crab_cavern_with_snowflakes_skips_preview_and_edit(self):
        crab_guild = SimpleNamespace(id=bs.CRAB_CAVERN_GUILD_ID)
        channels = [
            ("r-residentagents", 1562544598423965856, None, None),
            ("lounge", 1534452820995080192, None, None),
            ("lounge-thread", 900000000000000810, 1534452820995080192, crab_guild),
        ]
        msg = (
            "## **Handoff**\n"
            "Ping <@900000000000000011>, <@!900000000000000012>, "
            "<@&900000000000000033>, and <#900000000000000001>."
        )
        for ch_name, ch_id, parent_id, guild in channels:
            sent_msg = AsyncMock()
            sent_msg.edit = AsyncMock()
            channel = AsyncMock()
            channel.id = ch_id
            channel.name = ch_name
            channel.parent_id = parent_id
            channel.guild = guild
            channel.send = AsyncMock(return_value=sent_msg)

            res = await bshed._send_with_push_preview(channel, msg)
            self.assertIs(res, sent_msg)
            channel.send.assert_awaited_once_with(msg)
            sent_msg.edit.assert_not_called()

    async def test_scheduler_crab_cavern_without_snowflakes_keeps_two_step_preview(self):
        crab_guild = SimpleNamespace(id=bs.CRAB_CAVERN_GUILD_ID)
        channels = [
            ("r-residentagents", 1562544598423965856, None, None),
            ("lounge", 1534452820995080192, None, None),
            ("lounge-thread", 900000000000000811, 1534452820995080192, crab_guild),
        ]
        rich_msg = "## **Status Update**\nAll checks are green."
        for ch_name, ch_id, parent_id, guild in channels:
            sent_msg = AsyncMock()
            edited_msg = AsyncMock()
            sent_msg.edit = AsyncMock(return_value=edited_msg)
            channel = AsyncMock()
            channel.id = ch_id
            channel.name = ch_name
            channel.parent_id = parent_id
            channel.guild = guild
            channel.send = AsyncMock(return_value=sent_msg)

            res = await bshed._send_with_push_preview(channel, rich_msg)
            self.assertIs(res, edited_msg)
            initial_text = channel.send.call_args.args[0]
            self.assertEqual(initial_text, "Status Update\nAll checks are green.")
            sent_msg.edit.assert_awaited_once_with(content=rich_msg)

    async def test_pipeline_deliver_turn_output_crab_cavern_snowflakes_vs_markdown(self):
        crab_guild = SimpleNamespace(id=bs.CRAB_CAVERN_GUILD_ID)
        cases = [
            ("r-residentagents", 1562544598423965856, None, None),
            ("lounge", 1534452820995080192, None, None),
            ("crab-thread", 900000000000000812, 1562544598423965856, crab_guild),
        ]
        snowflake_text = (
            "## **Sync**\n"
            "Looping in <@900000000000000011> and <@!900000000000000012> "
            "from <#900000000000000001> (<@&900000000000000033>)"
        )
        markdown_only_text = "## **Sync**\nAll workers are nominal."

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            with (
                patch.object(bs, "DATA_DIR", tmp_path),
                patch.object(bs, "SESSION_METADATA_FILE", tmp_path / "session_meta.json"),
                patch.object(ch, "CHANNEL_WATERMARKS_FILE", tmp_path / "watermarks.json"),
                patch.object(bp, "find_new_artifacts", return_value=[]),
                patch.object(bp, "sync_credentials", return_value=None),
                patch.object(bp, "increment_bot_messages", return_value=None),
                patch.object(bp, "increment_gif_turn", return_value=1),
            ):
                for ch_name, ch_id, parent_id, guild in cases:
                    # 1. WITH snowflakes -> skip two-step preview, keep raw snowflakes on POST, zero edit()
                    target_ch = SimpleNamespace(
                        id=ch_id,
                        name=ch_name,
                        parent_id=parent_id,
                        guild=guild,
                        send=AsyncMock(),
                    )
                    sent_msg = AsyncMock()
                    sent_msg.edit = AsyncMock()
                    reply_target = AsyncMock()
                    reply_target.channel = target_ch
                    reply_target.guild = guild
                    reply_target.id = 900000000000000600
                    reply_target.reply = AsyncMock(return_value=sent_msg)

                    delivered = await bp.deliver_turn_output(
                        output_text=snowflake_text,
                        status_msg=None,
                        reply_target=reply_target,
                        mode="home",
                        channel_id=ch_id,
                        conv_id=f"conv-cc-sf-{ch_id}",
                        turn_start_time=time.time(),
                        bot=None,
                    )
                    self.assertEqual(len(delivered), 1)
                    initial_post = reply_target.reply.call_args.args[0]
                    self.assertEqual(initial_post, snowflake_text)
                    self.assertIn("<@900000000000000011>", initial_post)
                    self.assertIn("<@!900000000000000012>", initial_post)
                    self.assertIn("<#900000000000000001>", initial_post)
                    self.assertIn("<@&900000000000000033>", initial_post)
                    sent_msg.edit.assert_not_called()

                    # 2. WITHOUT snowflakes -> keep two-step plain-text push preview + edit()
                    sent_msg_plain = AsyncMock()
                    edited_msg_plain = AsyncMock()
                    sent_msg_plain.edit = AsyncMock(return_value=edited_msg_plain)
                    reply_target_plain = AsyncMock()
                    reply_target_plain.channel = target_ch
                    reply_target_plain.guild = guild
                    reply_target_plain.id = 900000000000000601
                    reply_target_plain.reply = AsyncMock(return_value=sent_msg_plain)

                    delivered_plain = await bp.deliver_turn_output(
                        output_text=markdown_only_text,
                        status_msg=None,
                        reply_target=reply_target_plain,
                        mode="home",
                        channel_id=ch_id,
                        conv_id=f"conv-cc-md-{ch_id}",
                        turn_start_time=time.time(),
                        bot=None,
                    )
                    self.assertEqual(len(delivered_plain), 1)
                    self.assertIs(delivered_plain[0], edited_msg_plain)
                    initial_plain = reply_target_plain.reply.call_args.args[0]
                    self.assertEqual(initial_plain, "Sync\nAll workers are nominal.")
                    sent_msg_plain.edit.assert_awaited_once_with(content=markdown_only_text, view=None)


def _run_outbox_rest_capture(omsg: dict) -> list[tuple[str, dict]]:
    """Invoke outbox.dispatch_via_rest with mocked urllib and return (method, json_body) calls."""
    calls: list[tuple[str, dict]] = []

    class _MockResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

        def read(self) -> bytes:
            return json.dumps({"id": "900000000000000999"}).encode("utf-8")

    def _fake_urlopen(req, timeout=15):
        calls.append((req.get_method(), json.loads(req.data.decode("utf-8"))))
        return _MockResp()

    with (
        patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "test_bot_token_123"}),
        patch("tools.outbox.record_dispatched_history"),
        patch("urllib.request.urlopen", side_effect=_fake_urlopen),
    ):
        ok = outbox_mod.dispatch_via_rest(omsg)
    assert ok is True
    return calls


def test_outbox_dispatch_via_rest_crab_cavern_snowflakes_and_home_preservation():
    # Crab Cavern WITH snowflakes -> single POST retaining raw snowflakes, zero PATCH calls
    for ch_name, ch_id in (
        ("r-residentagents", 1562544598423965856),
        ("lounge", 1534452820995080192),
        ("debug-huddle", 1549555629222404096),
    ):
        sf_content = (
            "## **Standup**\n"
            "Ping <@900000000000000011> <@!900000000000000012> "
            "<@&900000000000000033> in <#900000000000000001>"
        )
        calls = _run_outbox_rest_capture(
            {
                "id": f"outbox-sf-{ch_id}",
                "channel": ch_name,
                "channel_id": ch_id,
                "content": sf_content,
            }
        )
        assert [m for m, _ in calls] == ["POST"]
        post_content = calls[0][1]["content"]
        assert post_content == sf_content
        assert "<@900000000000000011>" in post_content
        assert "<@!900000000000000012>" in post_content
        assert "<@&900000000000000033>" in post_content
        assert "<#900000000000000001>" in post_content

    # Crab Cavern WITHOUT snowflakes -> keeps two-step push preview (POST stripped + PATCH rich)
    for ch_name, ch_id in (
        ("r-residentagents", 1562544598423965856),
        ("lounge", 1534452820995080192),
    ):
        md_content = "## **Standup**\nAll services nominal."
        calls = _run_outbox_rest_capture(
            {
                "id": f"outbox-md-{ch_id}",
                "channel": ch_name,
                "channel_id": ch_id,
                "content": md_content,
            }
        )
        assert [m for m, _ in calls] == ["POST", "PATCH"]
        assert calls[0][1]["content"] == "Standup\nAll services nominal."
        assert calls[1][1]["content"] == md_content

    # Home channel WITH snowflakes -> keeps existing two-step snowflake resolution + PATCH restore
    home_content = "## **Alert**\nPing <@900000000000000011> in <#900000000000000001>"
    home_calls = _run_outbox_rest_capture(
        {
            "id": "outbox-home-sf",
            "channel": "zero-ops",
            "channel_id": 1544953279664889888,
            "content": home_content,
        }
    )
    assert [m for m, _ in home_calls] == ["POST", "PATCH"]
    assert "<@" not in home_calls[0][1]["content"]
    assert "<#" not in home_calls[0][1]["content"]
    assert home_calls[1][1]["content"] == home_content
