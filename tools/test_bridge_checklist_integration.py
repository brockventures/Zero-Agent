"""
test_bridge_checklist_integration.py — Integration tests wiring Discord Components V2
Live Subtask Checklist Cards into TurnCoordinator, PersistentChannelWorker, and execute_agy_turn.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

worktree_root = str(Path(__file__).resolve().parent.parent)
if worktree_root not in sys.path:
    sys.path.insert(0, worktree_root)

from tools.bridge_checklist import (
    ACCENT_COLOR_ACTIVE,
    ACCENT_COLOR_DONE,
    ACCENT_COLOR_FAILED,
    ACCENT_COLOR_INTERRUPTED,
    ACCENT_COLOR_MIGRATED,
    ACCENT_COLOR_RETRY,
)
from tools.bridge_daemons import PersistentChannelWorker
from tools.bridge_engine import (
    TurnCoordinator,
    channel_steered_checklist_cards,
    steering_channels,
)
from tools.bridge_pipeline import TurnTimer
from tools.bridge_stream import AgyStreamParser


def _extract_view_texts(view: discord.ui.LayoutView) -> list[str]:
    texts: list[str] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
    return texts


def _extract_accent_color(view: discord.ui.LayoutView) -> int | None:
    for child in view.children:
        if isinstance(child, discord.ui.Container):
            return child.accent_color
    return None


def _make_update_steps_line(
    steps: list[dict[str, str]],
    *,
    tool_name: str = "update_steps",
    state: str = "RUNNING",
    top_level_event: str | None = None,
) -> bytes:
    if top_level_event is not None:
        payload = {
            "event": top_level_event,
            "tool_name": tool_name,
            "arguments": json.dumps({"steps": steps}),
        }
    else:
        payload = {
            "type": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": state,
                "tool_name": tool_name,
                "tool_info": {
                    "name": tool_name,
                    "parameters": {"steps": steps},
                },
            },
        }
    return (json.dumps(payload) + "\n").encode("utf-8")


def _make_agent_response_line(text: str, state: str = "DONE") -> bytes:
    payload = {
        "type": "step_update",
        "step_update": {
            "step_type": "agent_response",
            "state": state,
            "text_delta": text,
        },
    }
    return (json.dumps(payload) + "\n").encode("utf-8")


def _make_result_line(response: str = "All done.", conv_id: str = "conv-test-1") -> bytes:
    payload = {
        "event": "result",
        "result": {
            "conversation_id": conv_id,
            "status": "DONE",
            "response": response,
        },
    }
    return (json.dumps(payload) + "\n").encode("utf-8")


def _make_stream_reader(lines: list[bytes]) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    for line in lines:
        reader.feed_data(line)
    reader.feed_eof()
    return reader


def _make_fast_retry_sleep():
    real_sleep = asyncio.sleep

    async def _fast_sleep(delay, *args, **kwargs):
        # Skip multi-second retry backoff without starving ChecklistCardController._tick_loop(5.0).
        if delay in (0.2, 2.0, 4.0):
            return await real_sleep(0)
        return await real_sleep(delay, *args, **kwargs)

    return _fast_sleep


class TestTurnCoordinatorChecklistIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_stream_loop_posts_and_updates_card_with_ticker_disabled(self):
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        card_msg.delete = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)

        status_msg = MagicMock()
        status_msg.edit = AsyncMock()
        status_msg.delete = AsyncMock()

        with patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}):
            coord = TurnCoordinator(
                channel_id=900001,
                prompt="Deploy the new checklist card renderer",
                mode="home",
                reply_target=reply_target,
                status_msg=status_msg,
                conv_id="conv-1",
                turn_start_time=time.time() - 5.0,
            )

        coord.checklist_controller.min_edit_interval = 0.0

        lines = [
            _make_update_steps_line(
                [
                    {"title": "Inspect engine", "status": "in_progress"},
                    {"title": "Wire runner", "status": "pending"},
                ],
                tool_name="update_steps",
            ),
            _make_update_steps_line(
                [
                    {"title": "Inspect engine", "status": "done"},
                    {"title": "Wire runner", "status": "in_progress"},
                ],
                tool_name="default_api:update_steps",
                state="DONE",
            ),
            _make_update_steps_line(
                [
                    {"title": "Inspect engine", "status": "done"},
                    {"title": "Wire runner", "status": "done"},
                ],
                top_level_event="tool_call",
            ),
            _make_agent_response_line("Checklist integration completed cleanly."),
            _make_result_line("Checklist integration completed cleanly."),
        ]

        reader = _make_stream_reader(lines)
        parser = AgyStreamParser(conv_id="conv-1")
        timer = TurnTimer(channel_id=900001, channel_name="zero-ops")
        proc = MagicMock(pid=None, returncode=None)

        with (
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
        ):
            output = await coord.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": False, "auto_thread_escalation_enabled": False},
                worker_name="zero-ops",
            )

        self.assertIn("Checklist integration completed cleanly.", output)
        # Card posted via plain-text push preview then upgraded in-place to V2 LayoutView
        reply_target.reply.assert_awaited_once()
        self.assertEqual(
            reply_target.reply.call_args.args,
            ("Working on: Inspect engine (2 steps)",),
        )
        self.assertEqual(reply_target.reply.call_args.kwargs, {})
        first_edit_kw = card_msg.edit.call_args_list[0].kwargs
        self.assertIsNone(first_edit_kw.get("content"))
        self.assertIsInstance(first_edit_kw["view"], discord.ui.LayoutView)

        status_msg.delete.assert_awaited_once()
        status_msg.edit.assert_not_called()
        self.assertIsNone(coord.status_msg)
        self.assertIs(coord.checklist_controller.message, card_msg)
        self.assertGreaterEqual(card_msg.edit.await_count, 3)

        # Finalize card and verify all-done presentation
        finalized = await coord.finalize_checklist_card()
        self.assertTrue(finalized)
        final_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        joined = "\n".join(_extract_view_texts(final_view))
        self.assertNotIn("## ", joined)
        self.assertRegex(joined, r"-# Completed · 2/2 · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", joined)
        card_msg.delete.assert_not_called()

    async def test_update_steps_namespaced_sets_clean_action(self):
        with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
            coord = TurnCoordinator(
                channel_id=900002,
                prompt="Check tool action label",
                mode="home",
                reply_target=MagicMock(),
                status_msg=None,
                conv_id="conv-2",
            )

        ev = json.loads(
            _make_update_steps_line(
                [{"title": "Audit hooks", "status": "in_progress"}],
                tool_name="default_api:update_steps",
                state="RUNNING",
            ).decode("utf-8")
        )
        coord.process_stream_event(ev)
        self.assertEqual(coord.current_action, "Updating task checklist...")
        self.assertEqual(len(coord.checklist_controller.tracker.steps), 1)

    async def test_external_mode_opt_out_default_and_opt_in_override(self):
        reply_target = MagicMock()
        reply_target.reply = AsyncMock()
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()

        # Default external mode disables checklist cards
        with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
            coord_ext = TurnCoordinator(
                channel_id=900003,
                prompt="External channel task",
                mode="external",
                reply_target=reply_target,
                status_msg=status_msg,
                conv_id="conv-ext-1",
            )

        self.assertFalse(coord_ext.checklist_controller.enabled)
        ev = json.loads(
            _make_update_steps_line([{"title": "Step A", "status": "in_progress"}]).decode("utf-8")
        )
        coord_ext.process_stream_event(ev)
        self.assertFalse(await coord_ext.sync_checklist_card())
        reply_target.reply.assert_not_called()
        status_msg.delete.assert_not_called()
        self.assertIs(coord_ext.status_msg, status_msg)

        # Explicit external opt-in enables checklist cards
        ext_card = MagicMock()
        ext_card.edit = AsyncMock()
        reply_target.reply = AsyncMock(return_value=ext_card)

        with patch(
            "tools.bridge_engine.get_runtime_rules",
            return_value={"live_checklist_card_external_enabled": True},
        ):
            coord_ext_on = TurnCoordinator(
                channel_id=900003,
                prompt="External channel task opted in",
                mode="external",
                reply_target=reply_target,
                status_msg=status_msg,
                conv_id="conv-ext-2",
            )

        self.assertTrue(coord_ext_on.checklist_controller.enabled)
        coord_ext_on.process_stream_event(ev)
        self.assertTrue(await coord_ext_on.sync_checklist_card())
        reply_target.reply.assert_awaited_once()
        status_msg.delete.assert_awaited_once()
        self.assertIsNone(coord_ext_on.status_msg)

    async def test_card_free_turn_without_update_steps_preserves_plain_ticker(self):
        reply_target = MagicMock()
        reply_target.reply = AsyncMock()
        status_msg = MagicMock()
        status_msg.edit = AsyncMock()
        status_msg.delete = AsyncMock()

        with patch(
            "tools.bridge_engine.get_runtime_rules",
            return_value={"live_status_ticker_enabled": True},
        ):
            coord = TurnCoordinator(
                channel_id=900004,
                prompt="Quick single-step lookup",
                mode="home",
                reply_target=reply_target,
                status_msg=status_msg,
                conv_id="conv-plain",
                turn_start_time=time.time() - 5.0,
            )

        coord.last_status_edit = 0.0
        tool_line = (
            json.dumps(
                {
                    "type": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "RUNNING",
                        "tool_name": "view_file",
                        "tool_info": {
                            "name": "view_file",
                            "parameters": {"AbsolutePath": "/workspace/tools/bridge_engine.py"},
                        },
                    },
                }
            )
            + "\n"
        ).encode("utf-8")

        lines = [
            tool_line,
            _make_agent_response_line("Looked it up."),
            _make_result_line("Looked it up."),
        ]
        reader = _make_stream_reader(lines)
        parser = AgyStreamParser(conv_id="conv-plain")
        timer = TurnTimer(channel_id=900004, channel_name="zero-ops")
        proc = MagicMock(pid=None, returncode=None)

        with (
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
        ):
            await coord.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": True, "auto_thread_escalation_enabled": False},
                worker_name="zero-ops",
            )

        self.assertIsNone(coord.checklist_controller.message)
        self.assertFalse(await coord.finalize_checklist_card())
        reply_target.reply.assert_not_called()
        status_msg.delete.assert_not_called()
        status_msg.edit.assert_awaited()
        self.assertIs(coord.status_msg, status_msg)

    async def test_thread_escalation_handoff_detaches_root_and_posts_in_thread(self):
        root_card_msg = MagicMock()
        root_card_msg.edit = AsyncMock()

        thread_card_msg = MagicMock()
        thread_card_msg.edit = AsyncMock()

        mock_thread = MagicMock()
        mock_thread.id = 777001
        mock_thread.mention = "<#777001>"
        mock_thread.jump_url = "https://discord.com/channels/1/777001"
        mock_thread.send = AsyncMock(return_value=thread_card_msg)
        del mock_thread.reply  # Threads use .send, not .reply

        reply_target = MagicMock()
        reply_target.channel = MagicMock(spec=["id", "name"])
        reply_target.reply = AsyncMock(side_effect=[root_card_msg, MagicMock()])
        reply_target.create_thread = AsyncMock(return_value=mock_thread)

        root_home_channel_id = 1542081375287640084

        with (
            patch("tools.bridge_engine.TARGET_CHANNEL_ID", root_home_channel_id),
            patch("tools.bridge_engine.get_runtime_rules", return_value={}),
        ):
            coord = TurnCoordinator(
                channel_id=root_home_channel_id,
                prompt="Run long multi-step verification across subsystems",
                mode="home",
                reply_target=reply_target,
                status_msg=None,
                conv_id="conv-esc",
                turn_start_time=time.time() - 200.0,
            )

            # Initial update_steps posts live card in root channel
            ev1 = json.loads(
                _make_update_steps_line(
                    [
                        {"title": "Stage 1", "status": "done"},
                        {"title": "Stage 2", "status": "in_progress"},
                    ]
                ).decode("utf-8")
            )
            coord.process_stream_event(ev1)
            self.assertTrue(await coord.sync_checklist_card())
            self.assertIs(coord.checklist_controller.message, root_card_msg)

            # Escalate to thread
            escalated = await coord.check_thread_escalation(
                proc=None,
                escalation_enabled=True,
                escalation_seconds=180.0,
            )
            self.assertTrue(escalated)
            self.assertTrue(coord.escalated_to_thread)
            self.assertIs(coord.delivery_target, mock_thread)

            # Root card edited to migrated state (after initial push-preview upgrade), tracker stays active
            self.assertEqual(root_card_msg.edit.await_count, 2)
            migrated_view = root_card_msg.edit.call_args_list[1].kwargs["view"]
            self.assertEqual(_extract_accent_color(migrated_view), ACCENT_COLOR_MIGRATED)
            migrated_text = "\n".join(_extract_view_texts(migrated_view))
            self.assertIn("Continued in Thread", migrated_text)
            self.assertIn("⏸️ **Stage 2**", migrated_text)
            self.assertFalse(coord.checklist_controller.tracker.finalized)
            self.assertIsNone(coord.checklist_controller.message)
            self.assertEqual(coord.checklist_controller.last_edit_time, 0.0)

            # Subsequent update_steps immediately posts fresh live card in thread
            ev2 = json.loads(
                _make_update_steps_line(
                    [
                        {"title": "Stage 1", "status": "done"},
                        {"title": "Stage 2", "status": "done"},
                        {"title": "Stage 3", "status": "in_progress"},
                    ]
                ).decode("utf-8")
            )
            coord.process_stream_event(ev2)
            self.assertTrue(await coord.sync_checklist_card())
            mock_thread.send.assert_awaited_once()
            self.assertEqual(
                mock_thread.send.call_args.args,
                ("Working on: Stage 3 (3 steps)",),
            )
            self.assertIs(coord.checklist_controller.message, thread_card_msg)
            thread_view = thread_card_msg.edit.call_args_list[0].kwargs["view"]
            self.assertEqual(_extract_accent_color(thread_view), ACCENT_COLOR_ACTIVE)

            # Finalizing updates only the thread card, leaving root card untouched
            self.assertTrue(await coord.finalize_checklist_card())
            self.assertEqual(thread_card_msg.edit.await_count, 2)
            final_thread_view = thread_card_msg.edit.call_args_list[1].kwargs["view"]
            self.assertEqual(_extract_accent_color(final_thread_view), ACCENT_COLOR_DONE)
            final_thread_text = "\n".join(_extract_view_texts(final_thread_view))
            self.assertRegex(final_thread_text, r"-# Completed · 3/3 · \d+m(?: \d+s)? · <t:\d+:t>")
            self.assertNotIn(":R>", final_thread_text)
            self.assertEqual(root_card_msg.edit.await_count, 2)

    async def test_multi_step_tool_calls_auto_trigger_card_with_avatar_and_explicit_override(self):
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        card_msg.delete = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target._state = MagicMock()
        reply_target._state.user = MagicMock()
        reply_target._state.user.display_avatar = MagicMock()
        reply_target._state.user.display_avatar.url = "https://cdn.example.com/zero-bot.png"

        status_msg = MagicMock()
        status_msg.edit = AsyncMock()
        status_msg.delete = AsyncMock()

        with patch(
            "tools.bridge_engine.get_runtime_rules",
            return_value={"live_status_ticker_enabled": False},
        ):
            coord = TurnCoordinator(
                channel_id=900005,
                prompt="Debug and verify multi-step service issue",
                mode="home",
                reply_target=reply_target,
                status_msg=status_msg,
                conv_id="conv-auto",
                turn_start_time=time.time() - 1.0,
            )

        self.assertEqual(
            coord.checklist_controller.avatar_url, "https://cdn.example.com/zero-bot.png"
        )
        self.assertFalse(hasattr(coord.checklist_controller, "allow_auto_tool_steps"))
        coord.checklist_controller.min_edit_interval = 0.0

        def _tool_line(tname: str, params: dict) -> bytes:
            return (
                json.dumps(
                    {
                        "type": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "RUNNING",
                            "tool_name": tname,
                            "tool_info": {"name": tname, "parameters": params},
                        },
                    }
                )
                + "\n"
            ).encode("utf-8")

        lines = [
            _tool_line("view_file", {"AbsolutePath": "/workspace/tools/bridge_engine.py"}),
            _tool_line("grep_search", {"Query": "ChecklistCardController"}),
            _tool_line("run_command", {"CommandLine": "pytest tools/test_bridge_checklist.py -q"}),
            _make_agent_response_line("All checks verified."),
            _make_result_line("All checks verified.", conv_id="conv-auto"),
        ]
        reader = _make_stream_reader(lines)
        parser = AgyStreamParser(conv_id="conv-auto")
        timer = TurnTimer(channel_id=900005, channel_name="zero-ops")
        proc = MagicMock(pid=None, returncode=None)

        with (
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch(
                "tools.bridge_engine.check_transcript_turn_status",
                return_value={"has_active_tool": False},
            ),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
        ):
            output = await coord.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": False, "auto_thread_escalation_enabled": False},
                worker_name="zero-ops",
            )

        # Raw tool calls without explicit update_steps must NOT render a checklist card
        self.assertIn("All checks verified.", output)
        reply_target.reply.assert_not_called()
        status_msg.delete.assert_not_called()
        self.assertIs(coord.status_msg, status_msg)
        self.assertIsNone(coord.checklist_controller.message)
        self.assertEqual(coord.checklist_controller.tracker.steps, [])
        self.assertFalse(await coord.finalize_checklist_card())

        # Verify explicit update_steps renders polished V2 card (avatar, separators, pastel accent, no raw tool subtitle)
        card_msg2 = MagicMock()
        card_msg2.edit = AsyncMock()
        reply_target2 = MagicMock()
        reply_target2.reply = AsyncMock(return_value=card_msg2)
        reply_target2._state = MagicMock()
        reply_target2._state.user = MagicMock()
        reply_target2._state.user.display_avatar = MagicMock()
        reply_target2._state.user.display_avatar.url = "https://cdn.example.com/zero-bot.png"

        with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
            coord2 = TurnCoordinator(
                channel_id=900006,
                prompt="Explicit override test",
                mode="home",
                reply_target=reply_target2,
                status_msg=None,
                conv_id="conv-override",
            )
        coord2.checklist_controller.min_edit_interval = 0.0
        coord2.process_stream_event(json.loads(_tool_line("view_file", {"AbsolutePath": "/a/b.py"}).decode("utf-8")))
        self.assertFalse(coord2.checklist_controller.tracker.explicit_mode)
        self.assertEqual(coord2.checklist_controller.tracker.steps, [])

        coord2.process_stream_event(
            json.loads(
                _make_update_steps_line(
                    [
                        {"title": "Planned step 1", "status": "done"},
                        {"title": "Planned step 2", "status": "in_progress"},
                        {"title": "Planned step 3", "status": "pending"},
                    ]
                ).decode("utf-8")
            )
        )
        self.assertTrue(coord2.checklist_controller.tracker.explicit_mode)
        self.assertTrue(await coord2.sync_checklist_card())
        reply_target2.reply.assert_awaited_once()
        self.assertEqual(
            reply_target2.reply.call_args.args,
            ("Working on: Planned step 2 (3 steps)",),
        )
        card_msg2.edit.assert_awaited_once()
        posted_view = card_msg2.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(posted_view), ACCENT_COLOR_ACTIVE)
        thumbs = [item for item in posted_view.walk_children() if isinstance(item, discord.ui.Thumbnail)]
        self.assertEqual(thumbs, [])
        sections = [item for item in posted_view.walk_children() if isinstance(item, discord.ui.Section)]
        self.assertEqual(sections, [])
        seps = [item for item in posted_view.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps), 1)  # 1 footer boundary separator (compact layout)
        posted_text = "\n".join(_extract_view_texts(posted_view))
        self.assertNotIn("## ", posted_text)
        self.assertNotIn("Updating task checklist", posted_text)
        self.assertNotIn("Reading:", posted_text)

        # Subsequent raw tool call does not clobber explicit plan or add raw tool subtitle
        coord2.process_stream_event(json.loads(_tool_line("grep_search", {"Query": "foo"}).decode("utf-8")))
        self.assertEqual(
            [s.title for s in coord2.checklist_controller.tracker.steps],
            ["Planned step 1", "Planned step 2", "Planned step 3"],
        )
        coord2.process_stream_event(
            json.loads(
                _make_update_steps_line(
                    [
                        {"title": "Planned step 1", "status": "done"},
                        {"title": "Planned step 2", "status": "done"},
                        {"title": "Planned step 3", "status": "in_progress"},
                    ]
                ).decode("utf-8")
            )
        )
        self.assertTrue(await coord2.finalize_checklist_card())
        final_view = card_msg2.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        final_text = "\n".join(_extract_view_texts(final_view))
        self.assertNotIn("Searching:", final_text)
        self.assertRegex(final_text, r"-# Completed · 3/3 · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", final_text)

    async def test_silent_envelope_prompts_disable_card_and_sanitize_titles(self):
        for silent_prompt in (
            "[FORGE BUILD FAILURE ENVELOPE — build-123]\nChunk failed",
            "[SYSTEM REBOOT & STARTUP EVENT]\nBridge restarted",
        ):
            reply_target = MagicMock()
            reply_target.reply = AsyncMock()
            with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
                coord = TurnCoordinator(
                    channel_id=900007,
                    prompt=silent_prompt,
                    mode="home",
                    reply_target=reply_target,
                    status_msg=None,
                    conv_id="conv-silent",
                )
            self.assertFalse(coord.checklist_controller.enabled)
            coord.process_stream_event(
                json.loads(_make_update_steps_line([{"title": "Handle error", "status": "in_progress"}]).decode("utf-8"))
            )
            self.assertFalse(await coord.sync_checklist_card())
            reply_target.reply.assert_not_called()

        with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
            coord_forge = TurnCoordinator(
                channel_id=900008,
                prompt="[FORGE BUILD COMPLETION ENVELOPE]\n**Build Title:** Clean Build Title\nDone.",
                mode="home",
                reply_target=MagicMock(),
                status_msg=None,
                conv_id="conv-forge-ok",
            )
            coord_sys = TurnCoordinator(
                channel_id=900009,
                prompt="[System Time & Timezone]: Current time is 07:30 AM PT\n\nAudit container health",
                mode="home",
                reply_target=MagicMock(),
                status_msg=None,
                conv_id="conv-sys-title",
            )
        self.assertTrue(coord_forge.checklist_controller.enabled)
        self.assertEqual(coord_forge.checklist_controller.title, "Clean Build Title")
        self.assertTrue(coord_sys.checklist_controller.enabled)
        self.assertNotIn("System Time", coord_sys.checklist_controller.title)
        self.assertIn("Container", coord_sys.checklist_controller.title)

    async def test_bridge_pipeline_prompt_includes_update_steps_directive(self):
        from tools.bridge_pipeline import prepare_turn_prompt

        with (
            patch("tools.bridge_pipeline.get_gif_prompt_guidance", return_value=""),
            patch("tools.bridge_pipeline.get_runtime_rules", return_value={"early_ack_enabled": False}),
            patch("tools.bridge_pipeline.get_ambient_memory_context", return_value=""),
            patch("tools.channel_history.format_unseen_delta_context", return_value=""),
        ):
            prepared = prepare_turn_prompt(
                prompt="Investigate proxy timeout and restart nginx",
                mode="home",
                channel_id=900010,
                sess_key="900010",
            )

        self.assertIn("[Bridge Execution Invariant - Strictly Zero Internal Chatter Leaks]:", prepared)
        self.assertIn("update_steps", prepared)
        self.assertIn("3+ distinct steps", prepared)


class TestDaemonAndRunnerChecklistIntegration(unittest.IsolatedAsyncioTestCase):
    def _make_worker(self, channel_id: int = 910001, mode: str = "home") -> PersistentChannelWorker:
        worker = PersistentChannelWorker(
            channel_id=channel_id,
            name="test-ops",
            mode=mode,
            sess_key=str(channel_id),
            always_warm=False,
        )
        worker.is_ready = True
        worker.conv_id = "conv-daemon-1"
        worker.recycle = AsyncMock()
        worker.start = AsyncMock()
        return worker

    def _make_fake_proc(self, lines: list[bytes]) -> MagicMock:
        proc = MagicMock()
        proc.pid = 42424
        proc.returncode = None
        reader = asyncio.StreamReader()

        async def _feed_on_drain():
            for line in lines:
                reader.feed_data(line)
            reader.feed_eof()

        proc.stdin = MagicMock()
        proc.stdin.write = MagicMock()
        proc.stdin.drain = AsyncMock(side_effect=_feed_on_drain)
        proc.stdout = reader
        return proc

    async def test_daemon_keeps_finalized_card_visible_and_posts_reply_separately(self):
        worker = self._make_worker()
        worker.proc = self._make_fake_proc(
            [
                _make_update_steps_line(
                    [
                        {"title": "Gather metrics", "status": "done"},
                        {"title": "Publish report", "status": "in_progress"},
                    ]
                ),
                _make_agent_response_line("Report published."),
                _make_result_line("Report published.", conv_id="conv-daemon-1"),
            ]
        )

        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        card_msg.delete = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Run report"
        reply_target.channel = MagicMock(name="test-ops")
        reply_target.channel.name = "test-ops"

        status_msg = MagicMock()
        status_msg.id = 55501
        status_msg.delete = AsyncMock()

        call_order: list[str] = []
        original_edit = card_msg.edit

        async def _track_card_edit(*args, **kwargs):
            call_order.append("card_edit")
            return await original_edit(*args, **kwargs)

        card_msg.edit = AsyncMock(side_effect=_track_card_edit)

        async def _fake_deliver(**kwargs):
            call_order.append("deliver_turn_output")
            return []

        deliver_mock = AsyncMock(side_effect=_fake_deliver)

        with (
            patch("tools.bridge_daemons.increment_session_turn", return_value=1),
            patch.object(worker, "_check_high_water_compaction", return_value=(False, "")),
            patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
            patch("tools.bridge_daemons.update_beacon"),
            patch("tools.bridge_daemons.record_in_flight"),
            patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
            patch("tools.bridge_daemons.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
            patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.clear_in_flight"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
            patch("tools.bridge_daemons.get_turn_pending_tasks", return_value=[]),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
            patch("tools.bridge_daemons.deliver_turn_output", deliver_mock),
        ):
            result = await worker._execute_turn_core(
                prompt="Run report",
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=[],
            )

        self.assertEqual(result, "Report published.")
        # Card posted, status_msg deleted, finalized BEFORE deliver_turn_output
        reply_target.reply.assert_awaited_once()
        status_msg.delete.assert_awaited_once()
        card_msg.delete.assert_not_called()
        self.assertIn("card_edit", call_order)
        self.assertLess(call_order.index("card_edit"), call_order.index("deliver_turn_output"))

        # Finalized card transitioned remaining in_progress step to done
        final_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        final_text = "\n".join(_extract_view_texts(final_view))
        self.assertNotIn("## ", final_text)
        self.assertRegex(final_text, r"-# Completed · 2/2 · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", final_text)
        self.assertNotIn("🔄", final_text)

        # deliver_turn_output receives status_msg=None so final reply posts separately below card
        deliver_mock.assert_awaited_once()
        self.assertIsNone(deliver_mock.call_args.kwargs["status_msg"])

    async def test_daemon_timeout_and_finalize_error_resilience(self):
        worker = self._make_worker(channel_id=910002)
        worker.proc = self._make_fake_proc([])

        card_msg = MagicMock()
        card_msg.edit = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Run slow build"
        reply_target.channel = MagicMock(name="test-ops")
        reply_target.channel.name = "test-ops"

        captured_coord: list[TurnCoordinator] = []

        async def _timeout_stream_loop(self_coord, **kwargs):
            captured_coord.append(self_coord)
            ev = json.loads(
                _make_update_steps_line(
                    [{"title": "Compile firmware", "status": "in_progress"}]
                ).decode("utf-8")
            )
            self_coord.process_stream_event(ev)
            await self_coord.sync_checklist_card()
            self_coord.timed_out = True
            raise TimeoutError("Turn watchdog timeout (300s step idle)")

        with (
            patch("tools.bridge_daemons.increment_session_turn", return_value=1),
            patch.object(worker, "_check_high_water_compaction", return_value=(False, "")),
            patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
            patch("tools.bridge_daemons.update_beacon"),
            patch("tools.bridge_daemons.record_in_flight"),
            patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
            patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.clear_in_flight"),
            patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
            patch.object(TurnCoordinator, "execute_stream_loop", _timeout_stream_loop),
            self.assertRaises(TimeoutError),
        ):
            await worker._execute_turn_core(
                prompt="Run slow build",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
            )

        coord = captured_coord[0]
        self.assertTrue(coord.checklist_controller.tracker.finalized)
        self.assertEqual(coord.checklist_controller.tracker.final_state, "timed_out")
        self.assertEqual(coord.checklist_controller.tracker.steps[0].status, "failed")
        self.assertEqual(card_msg.edit.await_count, 2)
        fail_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(fail_view), ACCENT_COLOR_FAILED)
        fail_text = "\n".join(_extract_view_texts(fail_view))
        self.assertNotIn("## ", fail_text)
        self.assertNotIn("/1", fail_text)
        self.assertRegex(fail_text, r"-# Timed Out · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", fail_text)

        # Verify Discord edit errors during finalize NEVER mask original exception
        card_msg_boom = MagicMock()
        card_msg_boom.edit = AsyncMock(side_effect=RuntimeError("Discord 503"))
        reply_target.reply = AsyncMock(return_value=card_msg_boom)

        async def _runtime_fail_stream_loop(self_coord, **kwargs):
            ev = json.loads(
                _make_update_steps_line([{"title": "Step X", "status": "in_progress"}]).decode("utf-8")
            )
            self_coord.process_stream_event(ev)
            await self_coord.sync_checklist_card()
            raise ValueError("Original turn boom")

        with (
            patch("tools.bridge_daemons.increment_session_turn", return_value=1),
            patch.object(worker, "_check_high_water_compaction", return_value=(False, "")),
            patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
            patch("tools.bridge_daemons.update_beacon"),
            patch("tools.bridge_daemons.record_in_flight"),
            patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
            patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.clear_in_flight"),
            patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
            patch.object(TurnCoordinator, "execute_stream_loop", _runtime_fail_stream_loop),
            self.assertRaisesRegex(ValueError, "Original turn boom"),
        ):
            await worker._execute_turn_core(
                prompt="Run failing task",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
            )

    async def test_daemon_settle_reinvocation_and_steering_finalize_card(self):
        # 1. deliver_output=False (settle reinvocation path) suppresses duplicate checklist card creation
        worker = self._make_worker(channel_id=910003)
        worker.proc = self._make_fake_proc(
            [
                _make_update_steps_line([{"title": "Settle check", "status": "in_progress"}]),
                _make_agent_response_line("Settled output."),
                _make_result_line("Settled output.", conv_id="conv-daemon-1"),
            ]
        )

        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Settle"
        reply_target.channel = MagicMock(name="test-ops")
        reply_target.channel.name = "test-ops"

        with (
            patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
            patch("tools.bridge_daemons.update_beacon"),
            patch("tools.bridge_daemons.record_in_flight"),
            patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
            patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.get_runtime_rules", return_value={}),
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.clear_in_flight"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
        ):
            res = await worker._execute_turn_core(
                prompt="Settle",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                is_settle_reinvocation=True,
                deliver_output=False,
            )

        self.assertEqual(res, "Settled output.")
        reply_target.reply.assert_not_called()
        card_msg.edit.assert_not_called()

        # 2. Mid-turn steering exit pauses active card in-place and stashes it for handoff
        worker2 = self._make_worker(channel_id=910004)
        worker2.proc = self._make_fake_proc([])
        card_msg2 = MagicMock()
        card_msg2.id = 610004
        card_msg2.edit = AsyncMock()
        reply_target2 = MagicMock()
        reply_target2.reply = AsyncMock(return_value=card_msg2)
        reply_target2.reference = None
        reply_target2.content = "Steered task"
        reply_target2.channel = MagicMock(name="test-ops")
        reply_target2.channel.name = "test-ops"

        async def _steered_stream_loop(self_coord, **kwargs):
            ev = json.loads(
                _make_update_steps_line([{"title": "Initial step", "status": "in_progress"}]).decode("utf-8")
            )
            self_coord.process_stream_event(ev)
            await self_coord.sync_checklist_card()
            steering_channels.add(worker2.channel_id)
            return ""

        try:
            with (
                patch("tools.bridge_daemons.increment_session_turn", return_value=1),
                patch.object(worker2, "_check_high_water_compaction", return_value=(False, "")),
                patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_daemons.update_beacon"),
                patch("tools.bridge_daemons.record_in_flight"),
                patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
                patch.object(TurnCoordinator, "execute_stream_loop", _steered_stream_loop),
            ):
                ret = await worker2._execute_turn_core(
                    prompt="Steered task",
                    status_msg=None,
                    reply_target=reply_target2,
                    attachments=[],
                )
            self.assertIsNone(ret)
            self.assertEqual(card_msg2.edit.await_count, 2)
            paused_view = card_msg2.edit.call_args.kwargs["view"]
            self.assertEqual(_extract_accent_color(paused_view), ACCENT_COLOR_ACTIVE)
            paused_text = "\n".join(_extract_view_texts(paused_view))
            self.assertIn("Updating Plan", paused_text)
            self.assertIn("⏸️ **Initial step**", paused_text)
            self.assertIn(worker2.channel_id, channel_steered_checklist_cards)
            self.assertIs(channel_steered_checklist_cards[worker2.channel_id]["message"], card_msg2)
        finally:
            steering_channels.discard(worker2.channel_id)
            channel_steered_checklist_cards.pop(worker2.channel_id, None)

    async def test_runner_pty_loop_syncs_and_finalizes_checklist_card(self):
        import tools.bridge_runner as br

        r_fd, w_fd = os.pipe()
        payload_bytes = (
            _make_update_steps_line(
                [
                    {"title": "Prepare PTY", "status": "done"},
                    {"title": "Finish output", "status": "in_progress"},
                ]
            )
            + _make_agent_response_line("PTY turn complete.")
            + _make_result_line("PTY turn complete.", conv_id="conv-pty-1")
        )
        os.write(w_fd, payload_bytes)
        os.close(w_fd)

        dummy_slave_r, dummy_slave_w = os.pipe()
        os.close(dummy_slave_r)

        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        card_msg.delete = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Run PTY task"
        reply_target.channel = MagicMock(name="test-pty")
        reply_target.channel.name = "test-pty"

        status_msg = MagicMock()
        status_msg.id = 88801
        status_msg.delete = AsyncMock()
        status_msg.edit = AsyncMock()

        fake_proc = MagicMock()
        fake_proc.pid = 51515
        fake_proc.returncode = 0
        fake_proc.wait = AsyncMock(return_value=0)

        deliver_mock = AsyncMock(return_value=[])

        with ExitStack() as stack:
            for ctx in (
                patch("tools.bridge_daemons.daemon_manager.is_dedicated_channel", return_value=False),
                patch("tools.bridge_runner.pty.openpty", return_value=(r_fd, dummy_slave_w)),
                patch("tools.bridge_runner.asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)),
                patch("tools.bridge_runner.kill_process_tree"),
                patch("tools.bridge_runner.sync_credentials"),
                patch("tools.bridge_runner.get_channel_session_id", return_value=None),
                patch("tools.bridge_runner.increment_session_turn", return_value=1),
                patch("tools.bridge_runner.check_compaction_needed", return_value=(False, "")),
                patch("tools.bridge_runner.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_runner.update_beacon"),
                patch("tools.bridge_runner.record_in_flight"),
                patch("tools.bridge_runner.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_runner.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_models.get_channel_model_override", return_value=None),
                patch("tools.bridge_runner.get_active_model", return_value=None),
                patch("tools.bridge_runner.deliver_turn_output", deliver_mock),
            ):
                stack.enter_context(ctx)
            await br.execute_agy_turn(
                prompt="Run PTY task",
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=[],
                mode="home",
                channel_id=920001,
            )

        reply_target.reply.assert_awaited_once()
        status_msg.delete.assert_awaited_once()
        status_msg.edit.assert_not_called()
        card_msg.edit.assert_awaited()
        final_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        final_text = "\n".join(_extract_view_texts(final_view))
        self.assertNotIn("## ", final_text)
        self.assertRegex(final_text, r"-# Completed · 2/2 · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", final_text)

        deliver_mock.assert_awaited_once()
        self.assertIsNone(deliver_mock.call_args.kwargs["status_msg"])

    async def test_runner_retry_finalizes_card_and_does_not_edit_deleted_status_msg(self):
        import tools.bridge_runner as br

        # Attempt 1: emits update_steps then transient stream drop error (no substantive output)
        r1, w1 = os.pipe()
        os.write(
            w1,
            _make_update_steps_line([{"title": "Connect upstream", "status": "in_progress"}])
            + b"Error: The stream was interrupted\n",
        )
        os.close(w1)
        s1_r, s1_w = os.pipe()
        os.close(s1_r)

        # Attempt 2: succeeds cleanly with final output
        r2, w2 = os.pipe()
        os.write(
            w2,
            _make_agent_response_line("Recovered on retry.")
            + _make_result_line("Recovered on retry.", conv_id="conv-pty-retry"),
        )
        os.close(w2)
        s2_r, s2_w = os.pipe()
        os.close(s2_r)

        card_msg = MagicMock()
        card_msg.edit = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Retry PTY task"
        reply_target.channel = MagicMock(name="test-pty")
        reply_target.channel.name = "test-pty"

        status_msg = MagicMock()
        status_msg.id = 88802
        status_msg.delete = AsyncMock()
        status_msg.edit = AsyncMock()

        proc1 = MagicMock(pid=51516, returncode=1, wait=AsyncMock(return_value=1))
        proc2 = MagicMock(pid=51517, returncode=0, wait=AsyncMock(return_value=0))
        deliver_mock = AsyncMock(return_value=[])

        with ExitStack() as stack:
            for ctx in (
                patch("tools.bridge_daemons.daemon_manager.is_dedicated_channel", return_value=False),
                patch("tools.bridge_runner.pty.openpty", side_effect=[(r1, s1_w), (r2, s2_w)]),
                patch(
                    "tools.bridge_runner.asyncio.create_subprocess_exec",
                    AsyncMock(side_effect=[proc1, proc2]),
                ),
                patch("tools.bridge_runner.asyncio.sleep", side_effect=_make_fast_retry_sleep()),
                patch("tools.bridge_runner.kill_process_tree"),
                patch("tools.bridge_runner.sync_credentials"),
                patch("tools.bridge_runner.get_channel_session_id", return_value=None),
                patch("tools.bridge_runner.increment_session_turn", return_value=1),
                patch("tools.bridge_runner.check_compaction_needed", return_value=(False, "")),
                patch("tools.bridge_runner.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_runner.update_beacon"),
                patch("tools.bridge_runner.record_in_flight"),
                patch("tools.bridge_runner.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_runner.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_models.get_channel_model_override", return_value=None),
                patch("tools.bridge_runner.get_active_model", return_value=None),
                patch("tools.bridge_runner.deliver_turn_output", deliver_mock),
            ):
                stack.enter_context(ctx)
            await br.execute_agy_turn(
                prompt="Retry PTY task",
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=[],
                mode="home",
                channel_id=920002,
            )

        # Attempt 1 card was posted via push preview, upgraded to V2, deleted status_msg, paused to Retrying, then finalized in-place as Completed on Attempt 2
        reply_target.reply.assert_awaited_once()
        status_msg.delete.assert_awaited_once()
        status_msg.edit.assert_not_called()
        self.assertEqual(card_msg.edit.await_count, 3)

        retry_view = card_msg.edit.call_args_list[1].kwargs["view"]
        self.assertEqual(_extract_accent_color(retry_view), ACCENT_COLOR_RETRY)
        retry_text = "\n".join(_extract_view_texts(retry_view))
        self.assertIn("-# Retrying", retry_text)
        self.assertIn("⏸️ **Connect upstream**", retry_text)

        final_view = card_msg.edit.call_args_list[2].kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        final_text = "\n".join(_extract_view_texts(final_view))
        self.assertRegex(final_text, r"-# Completed · \d+s · <t:\d+:t>")
        self.assertNotIn(":R>", final_text)
        deliver_mock.assert_awaited_once()
        self.assertIsNone(deliver_mock.call_args.kwargs["status_msg"])

    async def test_steering_in_place_handoff_with_and_without_new_steps(self):
        # Part A: Steered turn WITH new update_steps adopts card, deletes new status_msg, edits in-place
        ch_a = 910010
        ch_b = 910011
        worker_a = self._make_worker(channel_id=ch_a)
        worker_a.proc = self._make_fake_proc([])
        card_msg_a = MagicMock()
        card_msg_a.id = 70001
        card_msg_a.edit = AsyncMock()
        reply_a1 = MagicMock()
        reply_a1.reply = AsyncMock(return_value=card_msg_a)
        reply_a1.reference = None
        reply_a1.content = "Initial directive"
        reply_a1.channel = MagicMock(name="test-ops")
        reply_a1.channel.name = "test-ops"

        async def _steer_turn1(self_coord, **kwargs):
            self_coord.process_stream_event(
                json.loads(
                    _make_update_steps_line(
                        [{"title": "Old plan step", "status": "in_progress"}]
                    ).decode("utf-8")
                )
            )
            await self_coord.sync_checklist_card()
            steering_channels.add(ch_a)
            return ""

        try:
            with (
                patch("tools.bridge_daemons.increment_session_turn", return_value=1),
                patch.object(worker_a, "_check_high_water_compaction", return_value=(False, "")),
                patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_daemons.update_beacon"),
                patch("tools.bridge_daemons.record_in_flight"),
                patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.update_in_flight_checklist_msg"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
                patch.object(TurnCoordinator, "execute_stream_loop", _steer_turn1),
            ):
                await worker_a._execute_turn_core(
                    prompt="Initial directive",
                    status_msg=None,
                    reply_target=reply_a1,
                    attachments=[],
                )

            worker_a.proc = self._make_fake_proc(
                [
                    _make_update_steps_line(
                        [{"title": "Revised plan step", "status": "in_progress"}]
                    ),
                    _make_agent_response_line("Revised done."),
                    _make_result_line("Revised done.", conv_id="conv-daemon-1"),
                ]
            )
            status_msg_a2 = MagicMock()
            status_msg_a2.id = 70099
            status_msg_a2.delete = AsyncMock()
            reply_a2 = MagicMock()
            reply_a2.reply = AsyncMock()
            reply_a2.reference = None
            reply_a2.content = "Revised directive"
            reply_a2.channel = MagicMock(name="test-ops")
            reply_a2.channel.name = "test-ops"
            deliver_a2 = AsyncMock(return_value=[])

            with (
                patch("tools.bridge_daemons.increment_session_turn", return_value=2),
                patch.object(worker_a, "_check_high_water_compaction", return_value=(False, "")),
                patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_daemons.update_beacon"),
                patch("tools.bridge_daemons.record_in_flight"),
                patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_daemons.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={}),
                patch("tools.bridge_engine.update_in_flight_checklist_msg"),
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
                patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
                patch("tools.bridge_daemons.get_turn_pending_tasks", return_value=[]),
                patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
                patch("tools.bridge_daemons.deliver_turn_output", deliver_a2),
            ):
                res_a2 = await worker_a._execute_turn_core(
                    prompt="Revised directive",
                    status_msg=status_msg_a2,
                    reply_target=reply_a2,
                    attachments=[],
                )

            self.assertEqual(res_a2, "Revised done.")
            reply_a2.reply.assert_not_called()
            status_msg_a2.delete.assert_awaited_once()
            self.assertIsNone(deliver_a2.call_args.kwargs["status_msg"])
            # 1 push-preview upgrade + 1 Updating Plan + 1 adopted sync + 1 finalization
            self.assertEqual(card_msg_a.edit.await_count, 4)
            final_a_view = card_msg_a.edit.call_args_list[-1].kwargs["view"]
            self.assertEqual(_extract_accent_color(final_a_view), ACCENT_COLOR_DONE)
            final_a_text = "\n".join(_extract_view_texts(final_a_view))
            self.assertIn("Revised plan step", final_a_text)
            self.assertIn("Completed", final_a_text)

            # Part B: Steered turn WITHOUT new update_steps still deletes status_msg and finalizes inherited steps
            card_msg_b = MagicMock()
            card_msg_b.id = 70002
            card_msg_b.edit = AsyncMock()
            reply_b1 = MagicMock()
            reply_b1.reply = AsyncMock(return_value=card_msg_b)

            with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
                coord_b1 = TurnCoordinator(
                    channel_id=ch_b,
                    prompt="Initial multi-step",
                    mode="home",
                    reply_target=reply_b1,
                    status_msg=None,
                    conv_id="conv-b1",
                )
            coord_b1.process_stream_event(
                json.loads(
                    _make_update_steps_line(
                        [
                            {"title": "Step 1", "status": "done"},
                            {"title": "Step 2", "status": "in_progress"},
                        ]
                    ).decode("utf-8")
                )
            )
            with patch("tools.bridge_engine.update_in_flight_checklist_msg"):
                self.assertTrue(await coord_b1.sync_checklist_card())
                self.assertTrue(await coord_b1.handoff_checklist_for_steering())

            status_msg_b2 = MagicMock()
            status_msg_b2.id = 70199
            status_msg_b2.delete = AsyncMock()
            reply_b2 = MagicMock()
            reply_b2.reply = AsyncMock()

            with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
                coord_b2 = TurnCoordinator(
                    channel_id=ch_b,
                    prompt="Quick answer instead",
                    mode="home",
                    reply_target=reply_b2,
                    status_msg=status_msg_b2,
                    conv_id="conv-b1",
                )
            self.assertIs(coord_b2.checklist_controller.message, card_msg_b)
            with patch("tools.bridge_engine.update_in_flight_checklist_msg"):
                await coord_b2.sync_checklist_card()
            status_msg_b2.delete.assert_awaited_once()
            self.assertIsNone(coord_b2.status_msg)
            self.assertTrue(await coord_b2.finalize_checklist_card())
            reply_b2.reply.assert_not_called()
            final_b_view = card_msg_b.edit.call_args_list[-1].kwargs["view"]
            self.assertEqual(_extract_accent_color(final_b_view), ACCENT_COLOR_DONE)
            final_b_text = "\n".join(_extract_view_texts(final_b_view))
            self.assertRegex(final_b_text, r"-# Completed · 2/2 · \d+s · <t:\d+:t>")
            self.assertIn("Step 2", final_b_text)

            # Part C: Stale (>300s) stashed card is discarded
            channel_steered_checklist_cards[ch_b] = {
                "message": MagicMock(),
                "steps": [],
                "title": "Stale",
                "ts": time.time() - 305.0,
            }
            with patch("tools.bridge_engine.get_runtime_rules", return_value={}):
                coord_stale = TurnCoordinator(
                    channel_id=ch_b,
                    prompt="Fresh turn",
                    mode="home",
                    reply_target=reply_b2,
                    status_msg=None,
                    conv_id="conv-b2",
                )
            self.assertIsNone(coord_stale.checklist_controller.message)
            self.assertNotIn(ch_b, channel_steered_checklist_cards)
        finally:
            steering_channels.discard(ch_a)
            channel_steered_checklist_cards.pop(ch_a, None)
            channel_steered_checklist_cards.pop(ch_b, None)

    async def test_runner_retry_reuses_card_with_new_steps(self):
        import tools.bridge_runner as br

        r1, w1 = os.pipe()
        os.write(
            w1,
            _make_update_steps_line([{"title": "Initial step", "status": "in_progress"}])
            + b"Error: The stream was interrupted\n",
        )
        os.close(w1)
        s1_r, s1_w = os.pipe()
        os.close(s1_r)

        r2, w2 = os.pipe()
        os.write(
            w2,
            _make_update_steps_line([{"title": "Recovered step", "status": "done"}])
            + _make_agent_response_line("Retry with steps succeeded.")
            + _make_result_line("Retry with steps succeeded.", conv_id="conv-pty-retry-2"),
        )
        os.close(w2)
        s2_r, s2_w = os.pipe()
        os.close(s2_r)

        card_msg = MagicMock()
        card_msg.id = 71001
        card_msg.edit = AsyncMock()

        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Retry PTY with new steps"
        reply_target.channel = MagicMock(name="test-pty")
        reply_target.channel.name = "test-pty"

        proc1 = MagicMock(pid=51520, returncode=1, wait=AsyncMock(return_value=1))
        proc2 = MagicMock(pid=51521, returncode=0, wait=AsyncMock(return_value=0))
        deliver_mock = AsyncMock(return_value=[])

        with ExitStack() as stack:
            for ctx in (
                patch("tools.bridge_daemons.daemon_manager.is_dedicated_channel", return_value=False),
                patch("tools.bridge_runner.pty.openpty", side_effect=[(r1, s1_w), (r2, s2_w)]),
                patch(
                    "tools.bridge_runner.asyncio.create_subprocess_exec",
                    AsyncMock(side_effect=[proc1, proc2]),
                ),
                patch("tools.bridge_runner.asyncio.sleep", side_effect=_make_fast_retry_sleep()),
                patch("tools.bridge_runner.kill_process_tree"),
                patch("tools.bridge_runner.sync_credentials"),
                patch("tools.bridge_runner.get_channel_session_id", return_value=None),
                patch("tools.bridge_runner.increment_session_turn", return_value=1),
                patch("tools.bridge_runner.check_compaction_needed", return_value=(False, "")),
                patch("tools.bridge_runner.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_runner.update_beacon"),
                patch("tools.bridge_runner.record_in_flight"),
                patch("tools.bridge_runner.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_runner.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.update_in_flight_checklist_msg"),
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_models.get_channel_model_override", return_value=None),
                patch("tools.bridge_runner.get_active_model", return_value=None),
                patch("tools.bridge_runner.deliver_turn_output", deliver_mock),
            ):
                stack.enter_context(ctx)
            await br.execute_agy_turn(
                prompt="Retry PTY with new steps",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                mode="home",
                channel_id=920003,
            )

        reply_target.reply.assert_awaited_once()
        # 1 push-preview upgrade + 1 Retrying + 1 Adopted sync + 1 Finalized Completed
        self.assertEqual(card_msg.edit.await_count, 4)
        self.assertEqual(
            _extract_accent_color(card_msg.edit.call_args_list[1].kwargs["view"]),
            ACCENT_COLOR_RETRY,
        )
        final_view = card_msg.edit.call_args_list[-1].kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        self.assertIn("Recovered step", "\n".join(_extract_view_texts(final_view)))

    async def test_silent_envelope_reload_preserves_suppression_in_stream_loop(self):
        for silent_prompt in (
            "[FORGE BUILD FAILURE ENVELOPE — fg-123]\nBuild failed",
            "[SYSTEM REBOOT & STARTUP EVENT]\nRestarted cleanly",
        ):
            reply_target = MagicMock()
            reply_target.reply = AsyncMock()
            with patch(
                "tools.bridge_engine.get_runtime_rules",
                return_value={"live_checklist_card_enabled": True},
            ):
                coord = TurnCoordinator(
                    channel_id=900020,
                    prompt=silent_prompt,
                    mode="home",
                    reply_target=reply_target,
                    status_msg=None,
                    conv_id="conv-silent-reload",
                )

            reader = _make_stream_reader(
                [
                    _make_update_steps_line([{"title": "Should stay hidden", "status": "in_progress"}]),
                    _make_agent_response_line("Processed."),
                    _make_result_line("Processed.", conv_id="conv-silent-reload"),
                ]
            )
            parser = AgyStreamParser(conv_id="conv-silent-reload")
            timer = TurnTimer(channel_id=900020, channel_name="zero-ops")
            proc = MagicMock(pid=None, returncode=None)

            with (
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
                patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
            ):
                out = await coord.execute_stream_loop(
                    proc=proc,
                    stdout_reader=reader,
                    stream_parser=parser,
                    timer=timer,
                    rules={
                        "live_checklist_card_enabled": True,
                        "live_status_ticker_enabled": False,
                        "auto_thread_escalation_enabled": False,
                    },
                    worker_name="zero-ops",
                )

            self.assertIn("Processed.", out)
            self.assertFalse(coord.checklist_controller.enabled)
            reply_target.reply.assert_not_called()

    async def test_daemon_settle_guard_prevents_duplicate_card_end_to_end(self):
        worker = self._make_worker(channel_id=910012)
        worker.proc = self._make_fake_proc(
            [
                _make_update_steps_line([{"title": "Launch task", "status": "in_progress"}]),
                _make_agent_response_line("Launching background check."),
                _make_result_line("Launching background check.", conv_id="conv-settle-1"),
            ]
        )

        card_msg = MagicMock()
        card_msg.id = 72001
        card_msg.edit = AsyncMock()
        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "Run parent + settle"
        reply_target.channel = MagicMock(name="test-ops")
        reply_target.channel.name = "test-ops"
        deliver_mock = AsyncMock(return_value=[])

        async def _fake_evaluate_and_settle(
            *,
            conv_id,
            channel_id,
            mode,
            status_msg,
            reply_target,
            reinvoke_coro_fn,
            current_text,
        ):
            worker.proc = self._make_fake_proc(
                [
                    _make_update_steps_line([{"title": "Settle internal step", "status": "in_progress"}]),
                    _make_agent_response_line("Final settled summary."),
                    _make_result_line("Final settled summary.", conv_id=conv_id),
                ]
            )
            settled_out = await reinvoke_coro_fn(
                prompt="Follow up on background task",
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=[],
                is_settle_reinvocation=True,
                pre_settle_text=current_text,
            )
            return True, settled_out

        with (
            patch("tools.bridge_daemons.increment_session_turn", return_value=1),
            patch.object(worker, "_check_high_water_compaction", return_value=(False, "")),
            patch("tools.bridge_daemons.prepare_turn_prompt", return_value="prepared"),
            patch("tools.bridge_daemons.update_beacon"),
            patch("tools.bridge_daemons.record_in_flight"),
            patch("tools.bridge_daemons.consume_pending_choice_button_turn", return_value=False),
            patch("tools.bridge_daemons.get_runtime_rules", return_value={"live_checklist_card_enabled": True}),
            patch("tools.bridge_engine.get_runtime_rules", return_value={"live_checklist_card_enabled": True}),
            patch("tools.bridge_engine.update_in_flight_checklist_msg"),
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.clear_in_flight"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=0),
            patch("tools.bridge_daemons.get_turn_pending_tasks", return_value=["task-1"]),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
            patch("tools.task_settle.evaluate_and_settle_turn", side_effect=_fake_evaluate_and_settle),
            patch("tools.bridge_daemons.deliver_turn_output", deliver_mock),
        ):
            res = await worker._execute_turn_core(
                prompt="Run parent + settle",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
            )

        self.assertIn("Final settled summary.", res)
        # Only parent posted a checklist card; settle reinvocation did not spawn a second card
        reply_target.reply.assert_awaited_once()
        final_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        self.assertIn("Launch task", "\n".join(_extract_view_texts(final_view)))

    async def test_runner_eof_flushes_trailing_line_buffer(self):
        import tools.bridge_runner as br

        r_fd, w_fd = os.pipe()
        # Final update_steps line has NO trailing newline before EOF
        trailing_update = _make_update_steps_line(
            [
                {"title": "Parse stream", "status": "done"},
                {"title": "Flush EOF line", "status": "in_progress"},
            ]
        ).rstrip(b"\n")
        payload_bytes = (
            _make_agent_response_line("Trailing EOF output.")
            + _make_result_line("Trailing EOF output.", conv_id="conv-pty-eof")
            + trailing_update
        )
        os.write(w_fd, payload_bytes)
        os.close(w_fd)

        dummy_slave_r, dummy_slave_w = os.pipe()
        os.close(dummy_slave_r)

        card_msg = MagicMock()
        card_msg.id = 73001
        card_msg.edit = AsyncMock()
        reply_target = MagicMock()
        reply_target.reply = AsyncMock(return_value=card_msg)
        reply_target.reference = None
        reply_target.content = "EOF flush test"
        reply_target.channel = MagicMock(name="test-pty")
        reply_target.channel.name = "test-pty"

        fake_proc = MagicMock(pid=51530, returncode=0, wait=AsyncMock(return_value=0))
        deliver_mock = AsyncMock(return_value=[])

        with ExitStack() as stack:
            for ctx in (
                patch("tools.bridge_daemons.daemon_manager.is_dedicated_channel", return_value=False),
                patch("tools.bridge_runner.pty.openpty", return_value=(r_fd, dummy_slave_w)),
                patch("tools.bridge_runner.asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)),
                patch("tools.bridge_runner.kill_process_tree"),
                patch("tools.bridge_runner.sync_credentials"),
                patch("tools.bridge_runner.get_channel_session_id", return_value=None),
                patch("tools.bridge_runner.increment_session_turn", return_value=1),
                patch("tools.bridge_runner.check_compaction_needed", return_value=(False, "")),
                patch("tools.bridge_runner.prepare_turn_prompt", return_value="prepared"),
                patch("tools.bridge_runner.update_beacon"),
                patch("tools.bridge_runner.record_in_flight"),
                patch("tools.bridge_runner.consume_pending_choice_button_turn", return_value=False),
                patch("tools.bridge_runner.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.get_runtime_rules", return_value={"live_status_ticker_enabled": False}),
                patch("tools.bridge_engine.update_in_flight_checklist_msg"),
                patch("tools.bridge_engine.set_channel_session_id"),
                patch("tools.bridge_engine.update_beacon"),
                patch("tools.bridge_engine.clear_in_flight"),
                patch("tools.bridge_models.get_channel_model_override", return_value=None),
                patch("tools.bridge_runner.get_active_model", return_value=None),
                patch("tools.bridge_runner.deliver_turn_output", deliver_mock),
            ):
                stack.enter_context(ctx)
            await br.execute_agy_turn(
                prompt="EOF flush test",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                mode="home",
                channel_id=920004,
            )

        reply_target.reply.assert_awaited_once()
        final_view = card_msg.edit.call_args.kwargs["view"]
        self.assertEqual(_extract_accent_color(final_view), ACCENT_COLOR_DONE)
        final_text = "\n".join(_extract_view_texts(final_view))
        self.assertIn("Flush EOF line", final_text)
        self.assertRegex(final_text, r"-# Completed · 2/2 · \d+s · <t:\d+:t>")
        deliver_mock.assert_awaited_once()

    async def test_in_flight_checklist_persistence_and_startup_recovery(self):
        import tools.bridge_handlers as bh
        import tools.bridge_state as bs

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_in_flight = Path(tmpdir) / "in_flight_turn.json"
            with (
                patch.object(bs, "IN_FLIGHT_FILE", tmp_in_flight),
                patch.object(bh, "IN_FLIGHT_FILE", tmp_in_flight),
            ):
                # 1. Multi-channel in-flight recording + checklist attachment + retry preservation
                bs.record_in_flight(930001, "Deploy Nginx Fix", conv_id="c1", status_msg_id=101)
                self.assertTrue(
                    bs.update_in_flight_checklist_msg(930001, 2001, "Deploy Nginx Fix")
                )
                bs.record_in_flight(930001, "Deploy Nginx Fix", conv_id="c1", status_msg_id=101)
                bs.record_in_flight(930002, "Audit Cron Jobs", conv_id="c2", status_msg_id=102)
                self.assertTrue(
                    bs.update_in_flight_checklist_msg(930002, 2002, "Audit Cron Jobs")
                )

                persisted = json.loads(tmp_in_flight.read_text(encoding="utf-8"))
                self.assertEqual(persisted["930001"]["checklist_msg_id"], 2001)
                self.assertEqual(persisted["930001"]["attempts"], 2)
                self.assertEqual(persisted["930002"]["checklist_msg_id"], 2002)
                self.assertEqual(persisted["checklist_msg_id"], 2002)

                msg_status_1 = MagicMock(edit=AsyncMock())
                msg_card_1 = MagicMock(edit=AsyncMock())
                msg_status_2 = MagicMock(edit=AsyncMock())
                msg_card_2 = MagicMock(edit=AsyncMock())

                ch1 = MagicMock()
                ch1.fetch_message = AsyncMock(
                    side_effect=lambda mid: {101: msg_status_1, 2001: msg_card_1}[mid]
                )
                ch2 = MagicMock()
                ch2.fetch_message = AsyncMock(
                    side_effect=lambda mid: {102: msg_status_2, 2002: msg_card_2}[mid]
                )

                bot = MagicMock()
                bot.user = MagicMock()
                bot.user.display_avatar = MagicMock()
                bot.user.display_avatar.url = "https://cdn.example.com/zero.png"
                bot.get_channel = MagicMock(side_effect=lambda cid: {930001: ch1, 930002: ch2}.get(cid))

                prompt_out, attempts_out = await bh.recover_in_flight_turns_on_ready(bot)
                self.assertEqual(prompt_out, "Audit Cron Jobs")
                self.assertEqual(attempts_out, 1)
                self.assertFalse(tmp_in_flight.exists())

                msg_status_1.edit.assert_awaited_once()
                self.assertIn("interrupted repeatedly", msg_status_1.edit.call_args.kwargs["content"])
                msg_status_2.edit.assert_awaited_once()
                self.assertIn("system restart", msg_status_2.edit.call_args.kwargs["content"])

                for card_mock, expected_title in (
                    (msg_card_1, "Deploy Nginx Fix"),
                    (msg_card_2, "Audit Cron Jobs"),
                ):
                    card_mock.edit.assert_awaited_once()
                    v = card_mock.edit.call_args.kwargs["view"]
                    self.assertIsInstance(v, discord.ui.LayoutView)
                    self.assertEqual(_extract_accent_color(v), ACCENT_COLOR_INTERRUPTED)
                    txt = "\n".join(_extract_view_texts(v))
                    self.assertNotIn("## ", txt)
                    self.assertNotIn(expected_title, txt)
                    self.assertIn("⚠️ ", txt)
                    self.assertRegex(txt, r"-# Interrupted · <t:\d+:t>")

                # 2. Legacy flat top-level dict fallback
                tmp_in_flight.write_text(
                    json.dumps(
                        {
                            "channel_id": 930003,
                            "prompt": "Legacy flat task",
                            "status_msg_id": 103,
                            "checklist_msg_id": 2003,
                            "checklist_title": "Legacy Card",
                            "attempts": 2,
                        }
                    ),
                    encoding="utf-8",
                )
                msg_status_3 = MagicMock(edit=AsyncMock())
                msg_card_3 = MagicMock(edit=AsyncMock())
                ch3 = MagicMock()
                ch3.fetch_message = AsyncMock(
                    side_effect=lambda mid: {103: msg_status_3, 2003: msg_card_3}[mid]
                )
                bot.get_channel = MagicMock(side_effect=lambda cid: ch3 if cid == 930003 else None)

                legacy_prompt, legacy_attempts = await bh.recover_in_flight_turns_on_ready(bot)
                self.assertEqual(legacy_prompt, "Legacy flat task")
                self.assertEqual(legacy_attempts, 2)
                self.assertFalse(tmp_in_flight.exists())
                msg_status_3.edit.assert_awaited_once()
                msg_card_3.edit.assert_awaited_once()
                legacy_view = msg_card_3.edit.call_args.kwargs["view"]
                self.assertEqual(_extract_accent_color(legacy_view), ACCENT_COLOR_INTERRUPTED)
                legacy_txt = "\n".join(_extract_view_texts(legacy_view))
                self.assertNotIn("## ", legacy_txt)
                self.assertNotIn("Legacy Card", legacy_txt)
                self.assertIn("⚠️ ", legacy_txt)
                self.assertRegex(legacy_txt, r"-# Interrupted · <t:\d+:t>")


if __name__ == "__main__":
    unittest.main()
