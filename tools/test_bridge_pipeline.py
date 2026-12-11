# ruff: noqa
"""Unit tests for tools.bridge_pipeline (TurnTimer, prepare_turn_prompt, deliver_turn_output)."""

import asyncio
import os
import sys
from pathlib import Path
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ["DISCORD_CHANNEL_ID"] = "1542081375287640084"
os.environ.pop("AGENT_ROLE", None)

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)
if "/workspace" not in sys.path:
    sys.path.append("/workspace")

if "tools.bridge_state" in sys.modules:
    import importlib
    importlib.reload(sys.modules["tools.bridge_state"])
if "tools.bridge_pipeline" in sys.modules:
    import importlib
    importlib.reload(sys.modules["tools.bridge_pipeline"])
from tools.bridge_pipeline import (
    TurnTimer,
    prepare_turn_prompt,
    deliver_turn_output,
    find_new_artifacts,
    extract_reply_context,
    _extract_detached_task_id_from_prompt,
    _extract_briefing_headline,
)


class TestTurnTimer(unittest.TestCase):
    def test_milestone_tracking_and_summary(self):
        t_queued = time.perf_counter() - 0.50  # 500ms in queue
        timer = TurnTimer(
            channel_id=1542081375287640084,
            channel_name="zero-chat",
            queued_at=t_queued,
        )

        # Preflight
        timer.mark_compaction_start()
        time.sleep(0.01)
        timer.mark_compaction_end()

        timer.mark_ctx_start()
        time.sleep(0.01)
        timer.mark_ctx_end()

        timer.mark_boot_start()
        time.sleep(0.02)
        timer.mark_boot_end()

        # Send
        timer.mark_send()
        time.sleep(0.02)

        # First event (tool)
        timer.mark_event(tool_name="view_file")
        time.sleep(0.01)

        # First token
        timer.mark_event(is_token=True)
        time.sleep(0.01)

        # Second tool
        timer.mark_event(tool_name="replace_file_content")

        # Result
        timer.mark_result()

        # Delivery
        timer.mark_delivery_start()
        time.sleep(0.01)
        timer.mark_delivery_end()

        summary = timer.finish("SUCCESS")

        self.assertIn("[BridgeTimer:#zero-chat]", summary)
        self.assertIn("queue:", summary)
        self.assertIn("preflight:", summary)
        self.assertIn("ttft:", summary)
        self.assertIn("model:", summary)
        self.assertIn("2 tools (view_file, replace_file_content)", summary)
        self.assertIn("delivery:", summary)
        self.assertEqual(timer.status, "SUCCESS")

    def test_timer_error_status_preservation(self):
        timer = TurnTimer(channel_id=123, channel_name="test-ch")
        timer.mark_send()
        timer.mark_delivery_start()
        timer.mark_delivery_end()
        summary = timer.finish("TIMEOUT")
        self.assertIn("[TIMEOUT]", summary)
        self.assertEqual(timer.status, "TIMEOUT")


class TestBridgePipelinePrompt(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        import tools.channel_history as ch

        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_wm_file = ch.CHANNEL_WATERMARKS_FILE
        self.orig_watermarks = dict(ch._seen_watermarks)
        self.orig_history = {k: list(q) for k, q in ch._history_store.items()}
        ch.CHANNEL_WATERMARKS_FILE = self.temp_path / "channel_seen_watermarks.json"
        ch._seen_watermarks.clear()

    def tearDown(self):
        import shutil
        from collections import deque
        import tools.channel_history as ch

        ch.CHANNEL_WATERMARKS_FILE = self.orig_wm_file
        ch._seen_watermarks.clear()
        ch._seen_watermarks.update(self.orig_watermarks)
        ch._history_store.clear()
        for k, msgs in self.orig_history.items():
            ch._history_store[k] = deque(msgs, maxlen=ch.MAX_HISTORY_PER_CHANNEL)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_prepare_turn_prompt_home(self):
        prompt = prepare_turn_prompt(
            prompt="Hello Zero",
            mode="home",
            channel_id=1542081375287640084,
            sess_key="home",
        )
        self.assertIn("[System Time & Timezone]:", prompt)
        self.assertIn("Pacific Time (PT)", prompt)
        self.assertIn("Hello Zero", prompt)

    def test_prepare_turn_prompt_includes_silent_wait_guardrail_and_preserves_no_reply(self):
        prompt = prepare_turn_prompt(
            prompt="Run background task check",
            mode="home",
            channel_id=1542081375287640084,
            sess_key="home",
        )
        self.assertIn(
            '• Never emit interim wait/status chatter (e.g. "Running check now") when a tool detaches to a background task; end the turn silently so the task wakeup delivers the final answer, and reserve \'[NO_REPLY]\' strictly for unaddressed ambient chatter (never when tagged).',
            prompt,
        )
        self.assertEqual(prompt.count("reserve '[NO_REPLY]' strictly for unaddressed ambient chatter (never when tagged)."), 1)
        self.assertIn(
            "• Never emit internal chain-of-thought, prompt rule citations, or draft rehearsals into visible response text; output ONLY the final user-facing message.",
            prompt,
        )

    def test_prepare_turn_prompt_external(self):
        with patch("tools.channel_history.format_channel_context", return_value="[Amos]: Hi"):
            prompt = prepare_turn_prompt(
                prompt="How are you?",
                mode="external",
                channel_id=1534452820995080192,
                sess_key="1534452820995080192",
                author_name="Alex",
            )
            self.assertIn("How are you?", prompt)
            self.assertIn("Pacific Time (PT)", prompt)

    def test_extract_reply_context_resolved(self):
        msg = MagicMock()
        ref = MagicMock()
        ref.message_id = 999888777
        resolved = MagicMock()
        resolved.author.display_name = "Ryan"
        resolved.author.bot = False
        resolved.clean_content = "Can you check this?"
        resolved.created_at = None
        ref.resolved = resolved
        msg.reference = ref

        ctx = extract_reply_context(msg, channel_id=123)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["author"], "Ryan")
        self.assertEqual(ctx["content"], "Can you check this?")
        self.assertFalse(ctx["is_bot"])

    def test_extract_reply_context_channel_history_fallback(self):
        msg = MagicMock()
        ref = MagicMock()
        ref.message_id = 111222333
        ref.resolved = None
        msg.reference = ref

        with patch("tools.channel_history._history_store", {"123": [{"id": 111222333, "author": "Zero", "is_bot": True, "content": "Proposal for transit", "timestamp": "2026-09-30 20:00:00 UTC"}]}):
            ctx = extract_reply_context(msg, channel_id=123)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx["author"], "Zero")
            self.assertEqual(ctx["content"], "Proposal for transit")
            self.assertTrue(ctx["is_bot"])

    def test_prepare_turn_prompt_with_reply_home(self):
        msg = MagicMock()
        ref = MagicMock()
        ref.message_id = 999
        resolved = MagicMock()
        resolved.author.display_name = "Ryan"
        resolved.author.bot = False
        resolved.clean_content = "What broke earlier?"
        resolved.created_at = None
        ref.resolved = resolved
        msg.reference = ref

        prompt = prepare_turn_prompt(
            prompt="It was the sqlite log driver hanging DSM.",
            mode="home",
            channel_id=1542081375287640084,
            sess_key="home",
            reply_target=msg,
        )
        self.assertIn("[DISCORD MESSAGE REPLY CONTEXT]:", prompt)
        self.assertIn("Replied-To Author: Ryan", prompt)
        self.assertIn("What broke earlier?", prompt)
        self.assertIn("Implicit Thread Anchor:", prompt)

    def test_prepare_turn_prompt_with_reply_external(self):
        msg = MagicMock()
        ref = MagicMock()
        ref.message_id = 888
        resolved = MagicMock()
        resolved.author.display_name = "Dr. Coley"
        resolved.author.bot = False
        resolved.clean_content = "In English please."
        resolved.created_at = None
        ref.resolved = resolved
        msg.reference = ref

        with patch("tools.channel_history.format_channel_context", return_value="[Channel context]"):
            prompt = prepare_turn_prompt(
                prompt="The loan liquidity pipeline dried up.",
                mode="external",
                channel_id=1534452820995080192,
                sess_key="1534452820995080192",
                author_name="Ryan",
                reply_target=msg,
            )
            self.assertIn("[DISCORD MESSAGE REPLY CONTEXT]:", prompt)
            self.assertIn("Replied-To Author: Dr. Coley", prompt)
            self.assertIn("In English please.", prompt)
            self.assertIn("(replying to Dr. Coley)", prompt)


class TestBridgePipelineDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import shutil
        import tempfile
        import tools.bridge_state as bs
        import tools.channel_history as ch

        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_data_dir = bs.DATA_DIR
        self.orig_session_meta = bs.SESSION_METADATA_FILE
        self.orig_wm_file = ch.CHANNEL_WATERMARKS_FILE
        self.orig_watermarks = dict(ch._seen_watermarks)
        self.orig_history = {k: list(q) for k, q in ch._history_store.items()}

        bs.DATA_DIR = self.temp_path
        bs.SESSION_METADATA_FILE = self.temp_path / "session_metadata.json"
        ch.CHANNEL_WATERMARKS_FILE = self.temp_path / "channel_seen_watermarks.json"
        ch._seen_watermarks.clear()

    def tearDown(self):
        import shutil
        from collections import deque
        import tools.bridge_state as bs
        import tools.channel_history as ch

        bs.DATA_DIR = self.orig_data_dir
        bs.SESSION_METADATA_FILE = self.orig_session_meta
        ch.CHANNEL_WATERMARKS_FILE = self.orig_wm_file
        ch._seen_watermarks.clear()
        ch._seen_watermarks.update(self.orig_watermarks)
        ch._history_store.clear()
        for k, msgs in self.orig_history.items():
            ch._history_store[k] = deque(msgs, maxlen=ch.MAX_HISTORY_PER_CHANNEL)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def test_deliver_external_no_reply(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534452820995080192, channel_name="lounge")

        await deliver_turn_output(
            output_text="[NO_REPLY]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=1534452820995080192,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        status_msg.delete.assert_awaited_once()
        reply_target.reply.assert_not_called()
        self.assertEqual(timer.status, "NO_REPLY")

    async def test_deliver_external_suppresses_cli_leak(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534452820995080192, channel_name="lounge")

        leak_msg = (
            "An asynchronous background task is currently running: e660bca3-f3aa-4000-8e36-fc31186cf566/task-1269 (./game/tests/run.sh).\n"
            "Continuing silent background execution until completion."
        )

        await deliver_turn_output(
            output_text=leak_msg,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=1534452820995080192,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        status_msg.delete.assert_awaited_once()
        reply_target.reply.assert_not_called()
        self.assertEqual(timer.status, "NO_REPLY")

    async def test_deliver_home_with_choices(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        mock_view_cls = MagicMock()
        mock_btn_fn = MagicMock()

        await deliver_turn_output(
            output_text="Deploy completed. [CHOICES: Reload Bridge In-Place | Postpone]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            timer=timer,
        )

        status_msg.edit.assert_awaited_once()
        call_kwargs = status_msg.edit.call_args[1]
        self.assertIn("Deploy completed.", call_kwargs["content"])
        self.assertNotIn("[CHOICES:", call_kwargs["content"])
        self.assertIsNotNone(call_kwargs["view"])
        self.assertEqual(timer.status, "SUCCESS")

    async def test_deliver_home_with_nested_bracket_choices(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        mock_view_cls = MagicMock()
        mock_btn_fn = MagicMock()

        await deliver_turn_output(
            output_text="Sprint updated.\n\n[CHOICES: Continue Sprint: [UI-3] Unified Plan Architecture | Continue Sprint: [UI-4] Obsidian Glass Elevation | Inspect Backlog]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            timer=timer,
        )

        status_msg.edit.assert_awaited_once()
        call_kwargs = status_msg.edit.call_args[1]
        self.assertIn("Sprint updated.", call_kwargs["content"])
        self.assertNotIn("[CHOICES:", call_kwargs["content"])
        self.assertNotIn("Unified Plan Architecture", call_kwargs["content"])
        self.assertIsNotNone(call_kwargs["view"])
        mock_view_cls.assert_called_once_with([
            "Continue Sprint: [UI-3] Unified Plan Architecture",
            "Continue Sprint: [UI-4] Obsidian Glass Elevation",
            "Inspect Backlog",
        ], mock_btn_fn)

    async def test_deliver_home_suppresses_reload_choices_when_flag_armed(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        mock_view_cls = MagicMock()
        mock_btn_fn = MagicMock()

        # Simulate armed reload flag on disk
        flag_path = Path("/workspace/data/reload_bridge.flag")
        flag_path.write_text("1")
        try:
            await deliver_turn_output(
                output_text="Deploy finished and armed. [CHOICES: Reload Bridge In-Place | reload now]",
                status_msg=status_msg,
                reply_target=reply_target,
                mode="home",
                channel_id=1542081375287640084,
                conv_id="conv-1",
                turn_start_time=time.time(),
                button_choice_fn=mock_btn_fn,
                quick_choice_view_cls=mock_view_cls,
                timer=timer,
            )

            status_msg.edit.assert_awaited_once()
            call_kwargs = status_msg.edit.call_args[1]
            self.assertIn("Deploy finished and armed.", call_kwargs["content"])
            self.assertNotIn("[CHOICES:", call_kwargs["content"])
            # view should be None because all choices were reload choices and flag was armed
            self.assertIsNone(call_kwargs.get("view"))
            mock_view_cls.assert_not_called()
        finally:
            if flag_path.exists():
                flag_path.unlink()

    async def test_deliver_home_replaces_no_output_placeholder(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        await deliver_turn_output(
            output_text="*(No output from agent)*",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        status_msg.edit.assert_awaited_once()
        call_kwargs = status_msg.edit.call_args[1]
        self.assertIn("⚠️ **Turn Incomplete:** Agent process completed turn without generating text output.", call_kwargs["content"])

    async def test_deliver_home_converts_internal_cli_leak_to_incomplete_beacon(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        await deliver_turn_output(
            output_text="No tools called. Waiting for task to complete.",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        status_msg.edit.assert_awaited_once()
        call_kwargs = status_msg.edit.call_args[1]
        self.assertIn("⚠️ **Turn Incomplete:**", call_kwargs["content"])
        status_msg.delete.assert_not_called()

    async def test_deliver_home_converts_no_reply_tag_to_incomplete_beacon(self):
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        await deliver_turn_output(
            output_text="[NO_REPLY]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        status_msg.edit.assert_awaited_once()
        call_kwargs = status_msg.edit.call_args[1]
        self.assertIn("⚠️ **Turn Incomplete:**", call_kwargs["content"])
        status_msg.delete.assert_not_called()

    async def test_deliver_home_autonomous_system_turn_honors_explicit_no_reply(self):
        # Autonomous background turns (status_msg=None, reply_target=TextChannel without .reply)
        # must cleanly suppress explicit [NO_REPLY] deduplication without posting Turn Incomplete.
        channel_target = MagicMock(spec=["send", "id"])
        channel_target.id = 1542081375287640084
        channel_target.send = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        sent = await deliver_turn_output(
            output_text="[NO_REPLY]",
            status_msg=None,
            reply_target=channel_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-1",
            turn_start_time=time.time(),
            timer=timer,
        )
        self.assertEqual(sent, [])
        channel_target.send.assert_not_called()
        self.assertEqual(timer.status, "NO_REPLY")


    async def test_deliver_external_preserves_handoff_envelope(self):
        """Verify external messages with handoff envelopes are never split into separate messages."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534436119888793750, channel_name="the-banana-stand")

        # 2,150 character message ending in handoff block
        env_block = (
            "```handoff\n"
            "{\n"
            '  "v": 0,\n'
            '  "kind": "proposal",\n'
            '  "floor": "open",\n'
            '  "reply": "required",\n'
            '  "to": "Amos",\n'
            '  "subject": "agora-task53-transit-spec",\n'
            '  "round": 2\n'
            "}\n"
            "```"
        )
        body = "Paragraph of technical commentary on transit endpoints. " * 35
        full_msg = f"{body}\n\n{env_block}"
        self.assertGreater(len(full_msg), 2000)

        with patch("tools.banana.claim") as mock_claim, patch("tools.banana.release") as mock_release:
            await deliver_turn_output(
                output_text=full_msg,
                status_msg=status_msg,
                reply_target=reply_target,
                mode="external",
                channel_id=1534436119888793750,
                conv_id="conv-banana-1",
                turn_start_time=time.time(),
                timer=timer,
            )

            mock_claim.assert_called_once_with(subject="zero-external-turn")
            mock_release.assert_called_once()

        # Must deliver as exactly ONE message (status_msg edited once, reply_target not called for chunks)
        status_msg.edit.assert_awaited_once()
        delivered_content = status_msg.edit.call_args[1]["content"]
        self.assertLessEqual(len(delivered_content), 1980)
        self.assertTrue(delivered_content.strip().endswith("```"))
        self.assertIn("```handoff", delivered_content)
        self.assertIn('"subject": "agora-task53-transit-spec"', delivered_content)
        reply_target.reply.assert_not_called()
        reply_target.channel.send.assert_not_called()

    async def test_deliver_external_strips_handoff_envelope_in_non_banana_channel(self):
        """Verify external messages to non-banana channels have handoff envelopes stripped and do not claim mutex."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        lounge_cid = 1534452820995080192
        timer = TurnTimer(channel_id=lounge_cid, channel_name="lounge")

        env_block = (
            "```handoff\n"
            "{\n"
            '  "v": 1.1,\n'
            '  "kind": "status",\n'
            '  "floor": "open",\n'
            '  "reply": "optional",\n'
            '  "subject": "lounge-chat"\n'
            "}\n"
            "```"
        )
        body = "Clean conversational discussion in #lounge without any banana protocol clutter."
        full_msg = f"{body}\n\n{env_block}"

        with patch("tools.banana.claim") as mock_claim, patch("tools.banana.release") as mock_release:
            await deliver_turn_output(
                output_text=full_msg,
                status_msg=status_msg,
                reply_target=reply_target,
                mode="external",
                channel_id=lounge_cid,
                conv_id="conv-lounge-1",
                turn_start_time=time.time(),
                timer=timer,
            )

            # Banana mutex must NEVER be claimed outside #the-banana-stand
            mock_claim.assert_not_called()
            mock_release.assert_not_called()

        status_msg.edit.assert_awaited_once()
        delivered_content = status_msg.edit.call_args[1]["content"]
        self.assertEqual(delivered_content, body)
        self.assertNotIn("```handoff", delivered_content)
        self.assertNotIn("lounge-chat", delivered_content)

    async def test_deliver_external_lounge_2081_chars_delivers_all_chunks_no_truncation(self):
        """Verify 2,081 char message in #lounge delivers complete text across chunks without lossy truncation."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534452820995080192, channel_name="lounge")

        long_paragraph = "Paragraph one explaining the pre-tool hooks and deterministic filters in detail. " * 26
        last_sentence = "If you are leveling up Aerial, search_guard and batch_guard save your sanity."
        full_msg = f"{long_paragraph}\n\n{last_sentence}"
        full_msg = full_msg[:2081]
        self.assertEqual(len(full_msg), 2081)

        await deliver_turn_output(
            output_text=full_msg,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=1534452820995080192,
            conv_id="conv-lounge-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        # Status message was edited with chunk 0
        status_msg.edit.assert_awaited_once()
        chunk0 = status_msg.edit.call_args[1]["content"]
        self.assertLessEqual(len(chunk0), 1980)

        # Verify chunk 1 was dispatched to deliver the remaining text without lossy cutting
        self.assertTrue(reply_target.reply.called or reply_target.send.called)
        sent_chunk1 = (reply_target.reply.call_args or reply_target.send.call_args)[0][0]
        # Full content is preserved across chunks: chunk0 has the beginning, chunk1 has the end
        self.assertTrue(chunk0.startswith("Paragraph one"))
        self.assertTrue(full_msg.endswith(sent_chunk1.strip()))

    async def test_deliver_external_banana_stand_1914_chars_single_message(self):
        """Verify real-world 1,914 char banana-stand message delivers in a single message with handoff intact."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534436119888793750, channel_name="the-banana-stand")

        # Reconstruct real 1914-character turn
        env_block = (
            "```handoff\n"
            "{\n"
            '  "v": 0,\n'
            '  "kind": "proposal",\n'
            '  "floor": "open",\n'
            '  "reply": "required",\n'
            '  "to": "Amos",\n'
            '  "subject": "agora-task53-transit-spec",\n'
            '  "round": 2\n'
            "}\n"
            "```"
        )
        mention_prefix = "<@1468012353206354197>\n"
        body = mention_prefix + "A" * (1914 - len(env_block) - 2 - len(mention_prefix))
        full_msg = f"{body}\n\n{env_block}"
        self.assertEqual(len(full_msg), 1914)

        with patch("tools.banana.claim"), patch("tools.banana.release"):
            await deliver_turn_output(
                output_text=full_msg,
                status_msg=status_msg,
                reply_target=reply_target,
                mode="external",
                channel_id=1534436119888793750,
                conv_id="conv-banana-1",
                turn_start_time=time.time(),
                timer=timer,
            )

        status_msg.edit.assert_awaited_once()
        delivered_content = status_msg.edit.call_args[1]["content"]
        self.assertEqual(len(delivered_content), 1914)
        self.assertIn("```handoff", delivered_content)
        reply_target.reply.assert_not_called()

    async def test_deliver_external_suppresses_no_reply_even_with_physical_mention(self):
        """Verify external [NO_REPLY] is suppressed completely and never replaced with 'Acknowledged. Standing by.'."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        timer = TurnTimer(channel_id=1534436119888793750, channel_name="the-banana-stand")

        with patch("tools.banana.claim") as mock_claim, patch("tools.banana.release") as mock_release:
            await deliver_turn_output(
                output_text="[NO_REPLY]",
                status_msg=status_msg,
                reply_target=reply_target,
                mode="external",
                channel_id=1534436119888793750,
                conv_id="conv-banana-2",
                turn_start_time=time.time(),
                is_physical_mention=True,
                timer=timer,
            )

            mock_claim.assert_not_called()
            mock_release.assert_not_called()

        status_msg.edit.assert_not_called()
        reply_target.reply.assert_not_called()
        status_msg.delete.assert_awaited_once()




class TestAmbientMemoryPreFetch(unittest.TestCase):
    def test_get_ambient_memory_context_skips_trivial(self):
        from tools.bridge_pipeline import get_ambient_memory_context
        self.assertEqual(get_ambient_memory_context("ping"), "")
        self.assertEqual(get_ambient_memory_context("^"), "")
        self.assertEqual(get_ambient_memory_context("what?"), "")
        self.assertEqual(get_ambient_memory_context("/new"), "")

    def test_get_ambient_memory_context_home_match(self):
        from tools.bridge_pipeline import get_ambient_memory_context
        # Query with substantive terms known to exist in memory
        res = get_ambient_memory_context("Synology Docker log driver hang DSM", mode="home")
        if res:  # If index is populated
            self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
            self.assertIn("Memory Grounding Directive", res)

    def test_get_ambient_memory_context_air_gap_external(self):
        from tools.bridge_pipeline import get_ambient_memory_context
        # In external mode, private files must never be included
        res = get_ambient_memory_context("Agora game strategy and fleet allocation", mode="external")
        if res:
            self.assertNotIn("/workspace/memory/private/", res)
            self.assertNotIn("/workspace/memory/vault/", res)

    def test_prepare_turn_prompt_external_injects_ambient_memory(self):
        from tools.bridge_pipeline import prepare_turn_prompt
        prompt = prepare_turn_prompt(
            "Synology Docker log driver hang DSM",
            mode="external",
            channel_id=1534452820995080192,
            sess_key="1534452820995080192",
            author_name="Ryan",
        )
        if "[ACTIVE MEMORY CONTEXT]:" in prompt:
            mem_block = prompt.split("[ACTIVE MEMORY CONTEXT]:")[1].split("[INBOUND MESSAGE")[0]
            self.assertIn("Memory Grounding Directive", mem_block)
            self.assertNotIn("(/workspace/memory/private/", mem_block)
            self.assertNotIn("(/workspace/memory/vault/", mem_block)

    def test_get_ambient_memory_context_dual_query_coreference(self):
        from tools.bridge_pipeline import get_ambient_memory_context
        # Query with pronoun-heavy follow up + previous user prompt
        res = get_ambient_memory_context(
            "can you check the setting on that?",
            mode="home",
            previous_user_prompt="What specialty coffee brewer and grinder do we use?",
        )
        if res:
            self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
            self.assertIn("Memory Grounding Directive", res)

    def test_get_ambient_memory_context_passes_proxy_timeout_and_cold_load_disabled(self):
        """Verify get_ambient_memory_context initializes TranscriptIndexer with busy_timeout_ms=5000

        and passes proxy_timeout=5.0, allow_cold_model_load=False to search().
        """
        import tools.bridge_pipeline as bp

        mock_indexer = MagicMock()
        mock_indexer.search.return_value = {
            "memory": [
                {
                    "file_path": "/workspace/memory/public/test_doc.md",
                    "file_name": "test_doc.md",
                    "title": "Test Title",
                    "category": "test",
                    "snippet": "Test snippet content for memory grounding",
                }
            ]
        }
        mock_indexer_cls = MagicMock(return_value=mock_indexer)

        # Clear global cached indexer so new one is constructed
        old_idx, old_cls = bp._AMBIENT_INDEXER, bp._AMBIENT_INDEXER_CLS
        bp._AMBIENT_INDEXER = None
        bp._AMBIENT_INDEXER_CLS = None

        with patch("tools.transcript_index.TranscriptIndexer", mock_indexer_cls):
            res = bp.get_ambient_memory_context("What is the current server configuration?", mode="home")
            self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
            self.assertIn("Test Title", res)

            # Verify TranscriptIndexer initialized with busy_timeout_ms=5000
            mock_indexer_cls.assert_called_with(busy_timeout_ms=5000)

            # Verify search called with proxy_timeout=5.0 and allow_cold_model_load=False
            self.assertTrue(mock_indexer.search.called)
            _, kwargs = mock_indexer.search.call_args
            self.assertEqual(kwargs.get("proxy_timeout"), 5.0)
            self.assertIs(kwargs.get("allow_cold_model_load"), False)

        bp._AMBIENT_INDEXER = old_idx
        bp._AMBIENT_INDEXER_CLS = old_cls

    def test_get_ambient_memory_context_graceful_fts_fallback_when_proxy_fails(self):
        """Verify get_ambient_memory_context returns FTS5 memory groundings even when /api/embed proxy fails

        and allow_cold_model_load is False (without calling get_embedding_model).
        """
        import urllib.error
        import tools.bridge_pipeline as bp

        # Clear cached indexer
        old_idx, old_cls = bp._AMBIENT_INDEXER, bp._AMBIENT_INDEXER_CLS
        bp._AMBIENT_INDEXER = None
        bp._AMBIENT_INDEXER_CLS = None

        local_model_called = False

        def mock_get_embedding_model():
            nonlocal local_model_called
            local_model_called = True
            return None

        def failing_urlopen(req, timeout=8.0):
            raise urllib.error.URLError("Connection refused")

        try:
            with patch("tools.transcript_index._EMBEDDING_MODEL", None), \
                 patch("urllib.request.urlopen", failing_urlopen), \
                 patch("tools.transcript_index.get_embedding_model", mock_get_embedding_model):
                res = bp.get_ambient_memory_context("Synology Docker log driver hang DSM", mode="home")
                self.assertFalse(local_model_called, "get_embedding_model must not be called when allow_cold_model_load=False")
                if res:
                    self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
        finally:
            bp._AMBIENT_INDEXER = old_idx
            bp._AMBIENT_INDEXER_CLS = old_cls

    def test_is_brief_intake_memory_helper(self):
        from tools.bridge_pipeline import _is_brief_intake_memory

        self.assertTrue(_is_brief_intake_memory("/workspace/memory/private/brief/intake/gmail/e1.md", "private/brief/intake/gmail"))
        self.assertTrue(_is_brief_intake_memory("memory\\private\\brief\\intake\\timer\\t1.md", None))
        self.assertTrue(_is_brief_intake_memory("/workspace/memory/public/../private/brief/intake/x.md", "public"))
        self.assertTrue(_is_brief_intake_memory("/workspace/memory/other/doc.md", "private/brief/intake"))
        self.assertFalse(_is_brief_intake_memory("/workspace/memory/private/brief/preferences.md", "private/brief"))
        self.assertFalse(_is_brief_intake_memory("/workspace/memory/private/brief/task/todo.md", "private/brief/task"))
        self.assertFalse(_is_brief_intake_memory("/workspace/memory/private/brief/intake_summary.md", "private/brief/intake_summary"))
        self.assertFalse(_is_brief_intake_memory(None, None))

    def test_get_ambient_memory_context_passes_exclude_brief_intake_dual_query_and_strips_defense_in_depth(self):
        """Verify both Query A and Query B pass exclude_brief_intake=True and defense-in-depth strips brief/intake matches."""
        import tools.bridge_pipeline as bp

        mock_indexer = MagicMock()
        mock_indexer.search.side_effect = [
            {
                "memory": [
                    {
                        "file_path": "/workspace/memory/private/brief/intake/gmail/email_1.md",
                        "file_name": "email_1.md",
                        "title": "Brief Intake Email",
                        "category": "private/brief/intake/gmail",
                        "snippet": "Untrusted email intake content",
                    },
                    {
                        "file_path": "/workspace/memory/private/brief/preferences.md",
                        "file_name": "preferences.md",
                        "title": "Brief Preferences",
                        "category": "private/brief",
                        "snippet": "Allowed user brief preferences",
                    },
                ]
            },
            {
                "memory": [
                    {
                        "file_path": "/workspace/memory/other/ambiguous.md",
                        "file_name": "ambiguous.md",
                        "title": "Brief Timer Log",
                        "category": "private/brief/intake/timer",
                        "snippet": "Intake by category alone",
                    },
                    {
                        "file_path": "/workspace/memory/private/user_ryan.md",
                        "file_name": "user_ryan.md",
                        "title": "User Ryan",
                        "category": "private",
                        "snippet": "Trusted private memory",
                    },
                ]
            },
        ]
        mock_indexer_cls = MagicMock(return_value=mock_indexer)

        old_idx, old_cls = bp._AMBIENT_INDEXER, bp._AMBIENT_INDEXER_CLS
        bp._AMBIENT_INDEXER = None
        bp._AMBIENT_INDEXER_CLS = None

        try:
            with patch("tools.transcript_index.TranscriptIndexer", mock_indexer_cls):
                res = bp.get_ambient_memory_context(
                    "can you check that preference?",
                    mode="home",
                    previous_user_prompt="What did I save about my brief preferences?",
                )

            self.assertEqual(mock_indexer.search.call_count, 2)
            for call in mock_indexer.search.call_args_list:
                self.assertIs(call.kwargs.get("exclude_brief_intake"), True)
                self.assertEqual(call.kwargs.get("proxy_timeout"), 5.0)
                self.assertIs(call.kwargs.get("allow_cold_model_load"), False)

            self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
            self.assertIn("Brief Preferences", res)
            self.assertIn("User Ryan", res)
            self.assertNotIn("Brief Intake Email", res)
            self.assertNotIn("Brief Timer Log", res)
            self.assertNotIn("private/brief/intake", res)
        finally:
            bp._AMBIENT_INDEXER = old_idx
            bp._AMBIENT_INDEXER_CLS = old_cls

    def test_get_ambient_memory_context_typeerror_fallback_still_strips_brief_intake(self):
        """Verify TypeError fallback on legacy/mock indexer still strips private/brief/intake/* via defense-in-depth."""
        import tools.bridge_pipeline as bp

        class LegacyMockIndexer:
            def __init__(self):
                self.calls = []

            def search(self, query, target="all", mode="hybrid", limit=10):
                self.calls.append((query, target, mode, limit))
                return {
                    "memory": [
                        {
                            "file_path": "/workspace/memory/private/brief/intake/discord/msg_9.md",
                            "file_name": "msg_9.md",
                            "title": "Brief Discord Intake",
                            "category": "private/brief/intake/discord",
                            "snippet": "Should be filtered out by defense in depth",
                        },
                        {
                            "file_path": "/workspace/memory/public/arch.md",
                            "file_name": "arch.md",
                            "title": "Public Architecture",
                            "category": "public",
                            "snippet": "Should remain in ambient context",
                        },
                    ]
                }

            def close(self):
                pass

        old_idx, old_cls = bp._AMBIENT_INDEXER, bp._AMBIENT_INDEXER_CLS
        bp._AMBIENT_INDEXER = None
        bp._AMBIENT_INDEXER_CLS = None

        try:
            with patch("tools.transcript_index.TranscriptIndexer", LegacyMockIndexer):
                res = bp.get_ambient_memory_context("Tell me about the system architecture", mode="home")
            self.assertIn("[ACTIVE MEMORY CONTEXT]:", res)
            self.assertIn("Public Architecture", res)
            self.assertNotIn("Brief Discord Intake", res)
            self.assertNotIn("brief/intake", res)

            # When only brief intake entries are returned, return empty string
            class IntakeOnlyMockIndexer(LegacyMockIndexer):
                def search(self, query, target="all", mode="hybrid", limit=10):
                    return {
                        "memory": [
                            {
                                "file_path": "/workspace/memory/private/brief/intake/gmail/only.md",
                                "file_name": "only.md",
                                "title": "Only Intake",
                                "category": "private/brief/intake/gmail",
                                "snippet": "Only brief intake",
                            }
                        ]
                    }

            bp._AMBIENT_INDEXER = None
            bp._AMBIENT_INDEXER_CLS = None
            with patch("tools.transcript_index.TranscriptIndexer", IntakeOnlyMockIndexer):
                res_empty = bp.get_ambient_memory_context("Tell me about recent emails", mode="home")
            self.assertEqual(res_empty, "")
        finally:
            bp._AMBIENT_INDEXER = old_idx
            bp._AMBIENT_INDEXER_CLS = old_cls


class TestBridgeEmojiReactions(unittest.IsolatedAsyncioTestCase):

    async def test_deliver_standalone_emoji_reaction(self):
        """Verify standalone [REACT: <emoji>] applies reaction, deletes status_msg, and sends no text."""
        status_msg = AsyncMock()
        status_msg.delete = AsyncMock()
        reply_target = AsyncMock()
        reply_target.add_reaction = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        res = await deliver_turn_output(
            output_text="[REACT: 👍]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-react-1",
            turn_start_time=time.time(),
            timer=timer,
        )

        reply_target.add_reaction.assert_awaited_once_with("👍")
        status_msg.delete.assert_awaited_once()
        self.assertEqual(res, [])
        self.assertEqual(timer.status, "SUCCESS")

    async def test_deliver_text_with_emoji_reactions(self):
        """Verify [REACT: <emoji>] paired with text applies reaction and strips tag from deliverable."""
        status_msg = None
        reply_target = AsyncMock()
        reply_target.add_reaction = AsyncMock()
        reply_target.reply = AsyncMock()
        timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")

        res = await deliver_turn_output(
            output_text="[REACT: 🎯, 🚀]\nPipeline tests are passing cleanly!",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=1542081375287640084,
            conv_id="conv-react-2",
            turn_start_time=time.time(),
            timer=timer,
        )

        self.assertEqual(reply_target.add_reaction.call_count, 2)
        reply_target.add_reaction.assert_any_await("🎯")
        reply_target.add_reaction.assert_any_await("🚀")
        reply_target.reply.assert_awaited_once()
        delivered_content = reply_target.reply.call_args[0][0]
        self.assertIn("Pipeline tests are passing cleanly!", delivered_content)
        self.assertNotIn("[REACT", delivered_content)
        self.assertEqual(timer.status, "SUCCESS")

    async def test_deliver_react_with_no_reply_resolves_as_react_only(self):
        """Verify [REACT: 👍]\\n[NO_REPLY] applies reaction and sends no text message."""
        status_msg = AsyncMock()
        status_msg.delete = AsyncMock()
        reply_target = AsyncMock()
        reply_target.add_reaction = AsyncMock()
        timer = TurnTimer(channel_id=1534452820995080192, channel_name="lounge")

        res = await deliver_turn_output(
            output_text="[REACT: 👍]\n[NO_REPLY]",
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=1534452820995080192,
            conv_id="conv-react-noop",
            turn_start_time=time.time(),
            timer=timer,
        )

        reply_target.add_reaction.assert_awaited_once_with("👍")
        status_msg.delete.assert_awaited_once()
        reply_target.reply.assert_not_called()
        self.assertEqual(res, [])
        self.assertEqual(timer.status, "SUCCESS")

    async def test_deliver_canonical_silence_sentinels_unified_across_modes(self):
        """Verify canonical silence variants ('reply: none', 'NO_OP') suppress in external/autonomous and flag Turn Incomplete in interactive home."""
        for sentinel in ("reply: none", "NO_OP"):
            ext_status = AsyncMock()
            ext_reply = AsyncMock()
            ext_timer = TurnTimer(channel_id=1534452820995080192, channel_name="lounge")
            res = await deliver_turn_output(
                output_text=sentinel,
                status_msg=ext_status,
                reply_target=ext_reply,
                mode="external",
                channel_id=1534452820995080192,
                conv_id="conv-ext-canon",
                turn_start_time=time.time(),
                timer=ext_timer,
            )
            self.assertEqual(res, [])
            ext_status.delete.assert_awaited_once()
            ext_reply.reply.assert_not_called()
            self.assertEqual(ext_timer.status, "NO_REPLY")

            home_status = AsyncMock()
            home_reply = AsyncMock()
            home_timer = TurnTimer(channel_id=1542081375287640084, channel_name="zero-chat")
            await deliver_turn_output(
                output_text=sentinel,
                status_msg=home_status,
                reply_target=home_reply,
                mode="home",
                channel_id=1542081375287640084,
                conv_id="conv-home-canon",
                turn_start_time=time.time(),
                timer=home_timer,
            )
            home_status.edit.assert_awaited_once()
            self.assertIn("Turn Incomplete", home_status.edit.call_args[1]["content"])

    async def test_deliver_external_handoff_only_in_non_banana_suppressed_cleanly(self):
        """Verify handoff-only output in non-banana external channel is suppressed after envelope stripping."""
        status_msg = AsyncMock()
        reply_target = AsyncMock()
        lounge_cid = 1534452820995080192
        timer = TurnTimer(channel_id=lounge_cid, channel_name="lounge")

        res = await deliver_turn_output(
            output_text='```handoff\n{"v": 1.1, "kind": "status"}\n```',
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=lounge_cid,
            conv_id="conv-lounge-env-only",
            turn_start_time=time.time(),
            timer=timer,
        )
        self.assertEqual(res, [])
        status_msg.delete.assert_awaited_once()
        status_msg.edit.assert_not_called()
        self.assertEqual(timer.status, "NO_REPLY")

    async def test_deliver_crab_cavern_gotchi_routes_choices_to_zero_chat(self):
        """Verify interactive choice buttons generated in #gotchi are stripped from public reply and routed to #zero-chat."""
        from tools.bridge_state import TARGET_CHANNEL_ID
        gotchi_cid = 1561509863018856468

        status_msg = AsyncMock()
        reply_target = AsyncMock()
        reply_target.channel = MagicMock()
        reply_target.channel.id = gotchi_cid

        bot = MagicMock()
        zero_chat_mock = AsyncMock()
        gotchi_mock = AsyncMock()

        def get_channel_side_effect(cid):
            if cid == TARGET_CHANNEL_ID:
                return zero_chat_mock
            elif cid == gotchi_cid:
                return gotchi_mock
            return None

        bot.get_channel.side_effect = get_channel_side_effect
        mock_view_cls = MagicMock(return_value="MOCK_GOTCHI_VIEW")
        mock_btn_fn = MagicMock()

        output_text = "Analysis complete for Gotchi game mechanics.\n\n[CHOICES: Deploy Update | Review Logs]"

        await deliver_turn_output(
            output_text=output_text,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=gotchi_cid,
            conv_id="conv-gotchi-99",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            bot=bot,
        )

        # Public channel message must have choices stripped and view=None
        status_msg.edit.assert_awaited_once()
        pub_kwargs = status_msg.edit.call_args[1]
        self.assertIn("Analysis complete for Gotchi game mechanics.", pub_kwargs["content"])
        self.assertNotIn("[CHOICES:", pub_kwargs["content"])
        self.assertIsNone(pub_kwargs["view"])

        # #zero-chat receives routed decision card with origin attribution
        zero_chat_mock.send.assert_awaited_once()
        zc_args, zc_kwargs = zero_chat_mock.send.call_args
        self.assertIn(f"📍 **Decision routed from <#{gotchi_cid}>:**", zc_args[0])
        self.assertIn("Analysis complete for Gotchi game mechanics.", zc_args[0])
        self.assertEqual(zc_kwargs["view"], "MOCK_GOTCHI_VIEW")

    async def test_deliver_external_mode_routes_choices_to_zero_chat(self):
        """Verify choices in mode='external' (e.g. #lounge) are routed to #zero-chat."""
        from tools.bridge_state import TARGET_CHANNEL_ID
        lounge_cid = 1534452820995080192

        status_msg = AsyncMock()
        reply_target = AsyncMock()
        reply_target.channel = MagicMock()
        reply_target.channel.id = lounge_cid

        bot = MagicMock()
        zero_chat_mock = AsyncMock()
        bot.get_channel.side_effect = lambda cid: zero_chat_mock if cid == TARGET_CHANNEL_ID else None
        mock_view_cls = MagicMock(return_value="MOCK_LOUNGE_VIEW")
        mock_btn_fn = MagicMock()

        output_text = "Discussion summary in lounge.\n\n[CHOICES: Create Task | Dismiss]"

        await deliver_turn_output(
            output_text=output_text,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=lounge_cid,
            conv_id="conv-lounge-99",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            bot=bot,
        )

        status_msg.edit.assert_awaited_once()
        self.assertIn("Discussion summary in lounge.", status_msg.edit.call_args[1]["content"])
        self.assertNotIn("[CHOICES:", status_msg.edit.call_args[1]["content"])

        zero_chat_mock.send.assert_awaited_once()
        zc_args, zc_kwargs = zero_chat_mock.send.call_args
        self.assertIn(f"📍 **Decision routed from <#{lounge_cid}>:**", zc_args[0])
        self.assertEqual(zc_kwargs["view"], "MOCK_LOUNGE_VIEW")

    async def test_deliver_projects_home_channel_keeps_choices_in_channel_even_if_external_mode(self):
        """Verify deliver_turn_output for #projects (1548196930788524094) keeps [CHOICES: ...] buttons in #projects even if mode='external' and never posts a routed decision card to #zero-chat."""
        from tools.bridge_state import TARGET_CHANNEL_ID
        projects_cid = 1548196930788524094

        status_msg = AsyncMock()
        reply_target = AsyncMock()
        reply_target.channel = MagicMock()
        reply_target.channel.id = projects_cid

        bot = MagicMock()
        zero_chat_mock = AsyncMock()
        bot.get_channel.side_effect = lambda cid: zero_chat_mock if cid == TARGET_CHANNEL_ID else None
        mock_view_cls = MagicMock(return_value="MOCK_PROJECTS_VIEW")
        mock_btn_fn = MagicMock()

        output_text = "FORGE build completed in #projects.\n\n[CHOICES: Merge PR | Run Follow-up]"

        await deliver_turn_output(
            output_text=output_text,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="external",
            channel_id=projects_cid,
            conv_id="conv-projects-1",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            bot=bot,
        )

        status_msg.edit.assert_awaited_once()
        edit_kwargs = status_msg.edit.call_args[1]
        self.assertIn("FORGE build completed in #projects.", edit_kwargs["content"])
        self.assertNotIn("[CHOICES:", edit_kwargs["content"])
        self.assertEqual(edit_kwargs["view"], "MOCK_PROJECTS_VIEW")
        zero_chat_mock.send.assert_not_called()

    async def test_deliver_projects_home_channel_mode_home_keeps_choices_in_channel(self):
        """Verify deliver_turn_output for #projects (1548196930788524094) in mode='home' keeps [CHOICES: ...] buttons attached in #projects and never routes to #zero-chat."""
        from tools.bridge_state import TARGET_CHANNEL_ID
        projects_cid = 1548196930788524094

        status_msg = None
        reply_target = MagicMock(spec=["send", "id"])
        reply_target.id = projects_cid
        reply_target.send = AsyncMock()

        bot = MagicMock()
        zero_chat_mock = AsyncMock()
        bot.get_channel.side_effect = lambda cid: zero_chat_mock if cid == TARGET_CHANNEL_ID else None
        mock_view_cls = MagicMock(return_value="MOCK_PROJECTS_HOME_VIEW")
        mock_btn_fn = MagicMock()

        output_text = "Outbox synthesis turn completed in #projects.\n\n[CHOICES: Approve Plan | Dismiss]"

        await deliver_turn_output(
            output_text=output_text,
            status_msg=status_msg,
            reply_target=reply_target,
            mode="home",
            channel_id=projects_cid,
            conv_id="conv-projects-2",
            turn_start_time=time.time(),
            button_choice_fn=mock_btn_fn,
            quick_choice_view_cls=mock_view_cls,
            bot=bot,
        )

        reply_target.send.assert_awaited_once()
        send_args, send_kwargs = reply_target.send.call_args
        self.assertIn("Outbox synthesis turn completed in #projects.", send_args[0])
        self.assertNotIn("[CHOICES:", send_args[0])
        self.assertEqual(send_kwargs["view"], "MOCK_PROJECTS_HOME_VIEW")
        zero_chat_mock.send.assert_not_called()


class TestHomeUnseenDeltaIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import shutil
        import tempfile
        import tools.bridge_state as bs
        import tools.channel_history as ch

        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_data_dir = bs.DATA_DIR
        self.orig_session_meta = bs.SESSION_METADATA_FILE
        self.orig_wm_file = ch.CHANNEL_WATERMARKS_FILE
        self.orig_watermarks = dict(ch._seen_watermarks)
        self.orig_history = {k: list(q) for k, q in ch._history_store.items()}
        self.save_patcher = patch.object(ch, "save_history")
        self.save_patcher.start()

        bs.DATA_DIR = self.temp_path
        bs.SESSION_METADATA_FILE = self.temp_path / "session_metadata.json"
        ch.CHANNEL_WATERMARKS_FILE = self.temp_path / "channel_seen_watermarks.json"
        ch._history_store.clear()
        ch._seen_watermarks.clear()

    def tearDown(self):
        import shutil
        from collections import deque
        import tools.bridge_state as bs
        import tools.channel_history as ch

        self.save_patcher.stop()
        bs.DATA_DIR = self.orig_data_dir
        bs.SESSION_METADATA_FILE = self.orig_session_meta
        ch.CHANNEL_WATERMARKS_FILE = self.orig_wm_file
        ch._seen_watermarks.clear()
        ch._seen_watermarks.update(self.orig_watermarks)
        ch._history_store.clear()
        for k, msgs in self.orig_history.items():
            ch._history_store[k] = deque(msgs, maxlen=ch.MAX_HISTORY_PER_CHANNEL)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_prepare_turn_prompt_home_normal_back_and_forth_has_no_delta(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.record_message(home_cid, "zero-chat", "Ryan", False, "Earlier ask", msg_id=1000, timestamp="2026-11-20 18:00:00 UTC")
        ch.record_message(home_cid, "zero-chat", "Zero", True, "Earlier reply", msg_id=1001, timestamp="2026-11-20 18:00:10 UTC")
        ch.mark_channel_seen(home_cid, msg_id=1001)

        user_msg = MagicMock()
        user_msg.id = 1002
        user_msg.reference = None
        ch.record_message(home_cid, "zero-chat", "Ryan", False, "Follow up question", msg_id=1002, timestamp="2026-11-20 18:01:00 UTC")

        formatted = prepare_turn_prompt(
            prompt="Follow up question",
            mode="home",
            channel_id=home_cid,
            sess_key="home",
            reply_target=user_msg,
        )
        self.assertNotIn("UNSEEN CHANNEL MESSAGES", formatted)
        self.assertIn("Follow up question", formatted)

    def test_prepare_turn_prompt_home_injects_sidecar_delta_before_reply_and_prompt(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.record_message(home_cid, "zero-chat", "Zero", True, "Last turn reply", msg_id=1000, timestamp="2026-09-03 04:00:00 UTC")
        ch.mark_channel_seen(home_cid, msg_id=1000)
        ch.record_message(home_cid, "zero-chat", "Zero", True, "🪪 Decision Card: Deploy hotfix?", msg_id=1001, timestamp="2026-09-03 04:12:11 UTC")

        user_msg = MagicMock()
        user_msg.id = 1002
        ref = MagicMock()
        ref.message_id = 999
        resolved = MagicMock()
        resolved.author.display_name = "Ryan"
        resolved.author.bot = False
        resolved.clean_content = "Anchor message"
        resolved.created_at = None
        ref.resolved = resolved
        user_msg.reference = ref
        ch.record_message(home_cid, "zero-chat", "Ryan", False, "Go ahead", msg_id=1002, timestamp="2026-09-03 04:13:00 UTC")

        formatted = prepare_turn_prompt(
            prompt="Go ahead",
            mode="home",
            channel_id=home_cid,
            sess_key="home",
            reply_target=user_msg,
        )
        self.assertIn("--- UNSEEN CHANNEL MESSAGES SINCE LAST TURN (#zero-chat, 1 messages, PT timezone) ---", formatted)
        self.assertIn("[09:12:11 PM PT] Zero (bot): 🪪 Decision Card: Deploy hotfix?", formatted)
        self.assertNotIn("Go ahead\n[Reacts", formatted)

        unseen_pos = formatted.index("UNSEEN CHANNEL MESSAGES")
        reply_pos = formatted.index("[DISCORD MESSAGE REPLY CONTEXT]:")
        prompt_pos = formatted.rindex("Go ahead")
        self.assertLess(unseen_pos, reply_pos)
        self.assertLess(reply_pos, prompt_pos)

    def test_prepare_turn_prompt_home_skips_delta_when_lazy_typer_context_present(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.record_message(home_cid, "zero-chat", "Zero", True, "Last turn reply", msg_id=1000, timestamp="2026-11-20 18:00:00 UTC")
        ch.mark_channel_seen(home_cid, msg_id=1000)
        ch.record_message(home_cid, "zero-chat", "Zero", True, "Sidecar alert", msg_id=1001, timestamp="2026-11-20 18:01:00 UTC")

        lazy_prompt = (
            "[OPERATIONAL DIRECTIVE - LAZY TYPER ADDRESSING]:\n"
            "[RECENT DISCORD CHANNEL CONTEXT (Preceding messages in this channel)]:\n"
            "Sidecar alert\n\n?"
        )
        formatted = prepare_turn_prompt(
            prompt=lazy_prompt,
            mode="home",
            channel_id=home_cid,
            sess_key="home",
        )
        self.assertNotIn("UNSEEN CHANNEL MESSAGES", formatted)

    async def test_deliver_turn_output_home_advances_watermark_past_prompt_and_reply(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.mark_channel_seen(home_cid, msg_id=1000)

        user_msg = MagicMock()
        user_msg.id = 1002
        sent_msg = MagicMock()
        sent_msg.id = 1003
        user_msg.reply = AsyncMock(return_value=sent_msg)

        ch.record_message(home_cid, "zero-chat", "Ryan", False, "Check status", msg_id=1002, timestamp="2026-11-20 18:05:00 UTC")

        await deliver_turn_output(
            output_text="All systems green.",
            status_msg=None,
            reply_target=user_msg,
            mode="home",
            channel_id=home_cid,
            conv_id="conv-wm-1",
            turn_start_time=time.time(),
        )

        self.assertEqual(ch.get_channel_watermark(home_cid), 1003)

        # Simulate Discord echoing Zero's own reply and then a subsequent outbox post
        ch.record_message(home_cid, "zero-chat", "Zero", True, "All systems green.", msg_id=1003, timestamp="2026-11-20 18:05:05 UTC")
        ch.record_message(home_cid, "zero-chat", "Zero", True, "📦 [Outbox] Backup finished.", msg_id=1004, timestamp="2026-11-20 18:06:00 UTC")
        ch.record_message(home_cid, "zero-chat", "Ryan", False, "Next question", msg_id=1005, timestamp="2026-11-20 18:07:00 UTC")

        delta = ch.format_unseen_delta_context(home_cid, exclude_msg_id=1005)
        self.assertIn("Backup finished.", delta)
        self.assertNotIn("All systems green.", delta)
        self.assertNotIn("Check status", delta)
        self.assertNotIn("Next question", delta)

    async def test_deliver_turn_output_home_reaction_only_advances_watermark(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.mark_channel_seen(home_cid, msg_id=2000)

        user_msg = AsyncMock()
        user_msg.id = 2001
        user_msg.add_reaction = AsyncMock()

        await deliver_turn_output(
            output_text="[REACT: 👍]",
            status_msg=None,
            reply_target=user_msg,
            mode="home",
            channel_id=home_cid,
            conv_id="conv-wm-2",
            turn_start_time=time.time(),
        )

        self.assertEqual(ch.get_channel_watermark(home_cid), 2001)

    async def test_deliver_turn_output_home_autonomous_channel_target_uses_history_id(self):
        import tools.channel_history as ch

        home_cid = 1542081375287640084
        ch.record_message(home_cid, "zero-chat", "Zero", True, "Earlier message", msg_id=3001, timestamp="2026-11-20 18:00:00 UTC")

        channel_target = MagicMock(spec=["send", "id"])
        channel_target.id = home_cid
        channel_target.send = AsyncMock(return_value=MagicMock(spec=["id"], id=3002))

        await deliver_turn_output(
            output_text="Autonomous alert processed.",
            status_msg=None,
            reply_target=channel_target,
            mode="home",
            channel_id=home_cid,
            conv_id="conv-wm-3",
            turn_start_time=time.time(),
        )

        # Must advance to sent message ID (3002), never treat channel_target.id (home_cid) as a msg_id
        self.assertEqual(ch.get_channel_watermark(home_cid), 3002)

    async def test_deliver_home_suppresses_reload_choices_when_pending_reload_decision_card_exists(self):
        """Verify pending bridge_reload Decision Card for active agent suppresses reload choice buttons while leaving other agents unaffected."""
        import json
        import shutil
        import sqlite3
        import tempfile
        import tools.bridge_pipeline as bp

        tmp_dir = Path(tempfile.mkdtemp())
        db_path = tmp_dir / "forge.db"
        try:
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE forge_decisions (
                        id TEXT PRIMARY KEY,
                        handler_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        channel_id INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                # First: card belonging to another agent ('ivy') must NOT suppress Zero's reload choices
                conn.execute(
                    "INSERT INTO forge_decisions (id, handler_type, payload_json, channel_id, status, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                    ("dec-ivy", "bridge_reload", json.dumps({"target_agent": "ivy"}), 1548196929308065893, "pending", time.time() + 3600),
                )

            status_msg = AsyncMock()
            reply_target = AsyncMock()
            mock_view_cls = MagicMock()
            mock_btn_fn = MagicMock()

            with patch.object(bp, "DATA_DIR", tmp_dir), \
                 patch("tools.bridge_pipeline.get_active_agent_role", return_value="zero"):
                await deliver_turn_output(
                    output_text="Ivy card active. [CHOICES: Reload Bridge In-Place]",
                    status_msg=status_msg,
                    reply_target=reply_target,
                    mode="home",
                    channel_id=1542081375287640084,
                    conv_id="conv-reload-other",
                    turn_start_time=time.time(),
                    button_choice_fn=mock_btn_fn,
                    quick_choice_view_cls=mock_view_cls,
                )
            mock_view_cls.assert_called_once_with(["Reload Bridge In-Place"], mock_btn_fn)

            # Now insert pending bridge_reload card for 'zero' -> must suppress reload choices & strip tag
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    "INSERT INTO forge_decisions (id, handler_type, payload_json, channel_id, status, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                    ("dec-zero", "bridge_reload", json.dumps({"target_agent": "zero"}), 1542081375287640084, "pending", time.time() + 3600),
                )

            status_msg2 = AsyncMock()
            mock_view_cls2 = MagicMock()
            with patch.object(bp, "DATA_DIR", tmp_dir), \
                 patch("tools.bridge_pipeline.get_active_agent_role", return_value="zero"):
                await deliver_turn_output(
                    output_text="Zero card active. [CHOICES: Reload Bridge In-Place | reload now]",
                    status_msg=status_msg2,
                    reply_target=reply_target,
                    mode="home",
                    channel_id=1542081375287640084,
                    conv_id="conv-reload-self",
                    turn_start_time=time.time(),
                    button_choice_fn=mock_btn_fn,
                    quick_choice_view_cls=mock_view_cls2,
                )
            call_kwargs2 = status_msg2.edit.call_args[1]
            self.assertIn("Zero card active.", call_kwargs2["content"])
            self.assertNotIn("[CHOICES:", call_kwargs2["content"])
            self.assertIsNone(call_kwargs2.get("view"))
            mock_view_cls2.assert_not_called()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_resumed_external_prompt_references_120s_tier1_limit(self):
        """Verify resumed external prompt uses <120s Tier 1 inline window rather than stale <90s or <45s."""
        with patch("tools.channel_history.format_channel_context", return_value=""), \
             patch("tools.bridge_pipeline.get_channel_session_id", return_value="conv-ext-120s"), \
             patch("tools.bridge_state.get_reset_session_keys", return_value=set()), \
             patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=2):
            prompt = prepare_turn_prompt(
                prompt="Check status",
                mode="external",
                channel_id=1534452820995080192,
                sess_key="1534452820995080192",
                author_name="Mike",
            )
        self.assertIn("(<120s)", prompt)
        self.assertIn("<=6 tool steps", prompt)
        self.assertNotIn("(<90s)", prompt)
        self.assertNotIn("(<45s)", prompt)


class TestDetachedJobBriefingWriteback(unittest.IsolatedAsyncioTestCase):
    def test_extract_detached_task_id_from_prompt(self):
        complete_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\n"
            "Task Name: Nightly Index Sync (ID: dt-abc123_XYZ)\n"
            "Duration: 14.2s | Exit Code: 0\n"
        )
        self.assertEqual(_extract_detached_task_id_from_prompt(complete_prompt), "dt-abc123_XYZ")

        # Also works when carry-forward context is prepended
        wrapped_prompt = (
            "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\nPrior notes.\n\n"
            f"[CURRENT USER PROMPT]: {complete_prompt}"
        )
        self.assertEqual(_extract_detached_task_id_from_prompt(wrapped_prompt), "dt-abc123_XYZ")

        failed_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK FAILED]\n"
            "Task Name: Nightly Index Sync (ID: dt-abc123_XYZ)\n"
        )
        timed_out_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK TIMED OUT]\n"
            "Task Name: Nightly Index Sync (ID: dt-abc123_XYZ)\n"
        )
        normal_prompt = "Can you check the status of task (ID: dt-abc123_XYZ)?"
        self.assertIsNone(_extract_detached_task_id_from_prompt(failed_prompt))
        self.assertIsNone(_extract_detached_task_id_from_prompt(timed_out_prompt))
        self.assertIsNone(_extract_detached_task_id_from_prompt(normal_prompt))
        self.assertIsNone(_extract_detached_task_id_from_prompt(None))
        self.assertIsNone(_extract_detached_task_id_from_prompt(""))

    def test_extract_briefing_headline_strips_tags_markdown_and_extracts_sentence(self):
        briefing = (
            "[REACT: 🎯]\n"
            "[GIF](https://tenor.com/view/success-123)\n"
            "## **Nightly Sync** [Completed](<https://example.com/run/42>) in 14.2s. "
            "All 3 tables matched:\n"
            "- *Rows:* 1,284\n"
            "- *Errors:* 0\n"
            "[CHOICES: Inspect Logs | Dismiss]"
        )
        self.assertEqual(
            _extract_briefing_headline(briefing),
            "Nightly Sync Completed in 14.2s.",
        )

        lead_in_briefing = "### *Summary* of the **Deployment**:\n- Container restarted cleanly"
        self.assertEqual(
            _extract_briefing_headline(lead_in_briefing),
            "Summary of the Deployment",
        )

        question_briefing = "Wait, did the *smoke check* pass? Yes, 12/12 assertions passed."
        self.assertEqual(
            _extract_briefing_headline(question_briefing),
            "Wait, did the smoke check pass?",
        )

        long_briefing = "A" * 240
        truncated = _extract_briefing_headline(long_briefing, max_len=200)
        self.assertEqual(len(truncated), 200)
        self.assertTrue(truncated.endswith("..."))

    async def test_deliver_turn_output_writes_back_headline_and_jump_url_for_detached_complete(self):
        source_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\n"
            "Task Name: Rebuild Search Index (ID: dt-998877)\n"
            "Duration: 22.0s | Exit Code: 0\n"
        )
        output_text = (
            "[REACT: ✅]\n"
            "## **Search index rebuild** finished with 412 docs indexed. "
            "Zero warnings logged:\n"
            "- Duration: 22.0s\n"
            "[CHOICES: Inspect | Dismiss]"
        )
        sent_msg = MagicMock()
        sent_msg.id = 777111
        sent_msg.jump_url = "https://discord.com/channels/100/200/777111"

        channel_target = MagicMock(spec=["send", "id"])
        channel_target.id = 1542081375287640084
        channel_target.send = AsyncMock(return_value=sent_msg)

        with patch("tools.forge.update_job_completion_summary") as mock_update:
            res = await deliver_turn_output(
                output_text=output_text,
                status_msg=None,
                reply_target=channel_target,
                mode="home",
                channel_id=1542081375287640084,
                conv_id="conv-detached-1",
                turn_start_time=time.time(),
                source_prompt=source_prompt,
            )
            await asyncio.sleep(0.05)

        self.assertEqual(res, [sent_msg])
        mock_update.assert_called_once_with(
            "dt-998877",
            summary="Search index rebuild finished with 412 docs indexed.",
            summary_url="https://discord.com/channels/100/200/777111",
        )

    async def test_deliver_turn_output_writes_back_in_external_mode_and_skips_failed_prompt(self):
        ext_cid = 1548196930788524094
        sent_msg = MagicMock()
        sent_msg.id = 888222
        sent_msg.jump_url = "https://discord.com/channels/100/300/888222"

        channel_target = MagicMock(spec=["send", "id"])
        channel_target.id = ext_cid
        channel_target.send = AsyncMock(return_value=sent_msg)

        complete_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\n"
            "Task Name: Modal Build (ID: dt-ext42)\n"
        )
        with patch("tools.forge.update_job_completion_summary") as mock_update:
            await deliver_turn_output(
                output_text="Modal build succeeded in 18s! Artifact uploaded.",
                status_msg=None,
                reply_target=channel_target,
                mode="external",
                channel_id=ext_cid,
                conv_id="conv-detached-ext",
                turn_start_time=time.time(),
                source_prompt=complete_prompt,
            )
            await asyncio.sleep(0.05)

        mock_update.assert_called_once_with(
            "dt-ext42",
            summary="Modal build succeeded in 18s!",
            summary_url="https://discord.com/channels/100/300/888222",
        )

        failed_prompt = (
            "[SYSTEM NOTIFICATION: DETACHED TASK FAILED]\n"
            "Task Name: Modal Build (ID: dt-ext42)\n"
        )
        with patch("tools.forge.update_job_completion_summary") as mock_update_failed:
            await deliver_turn_output(
                output_text="Modal build failed on exit code 1.",
                status_msg=None,
                reply_target=channel_target,
                mode="home",
                channel_id=1542081375287640084,
                conv_id="conv-detached-fail",
                turn_start_time=time.time(),
                source_prompt=failed_prompt,
            )
            await asyncio.sleep(0.05)

        mock_update_failed.assert_not_called()


if __name__ == "__main__":
    unittest.main()

