#!/usr/bin/env python3
# ruff: noqa: ASYNC230, EXE001, F401, F841, FURB167, I001, UP017
"""
Unit test suite for bridge_handlers.py (Discord Bot Event Handlers, Routing & Dispatch).
"""

import asyncio
from datetime import datetime, timezone
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

WORKSPACE = Path(__file__).resolve().parent.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
elif sys.path[0] != str(WORKSPACE):
    sys.path.remove(str(WORKSPACE))
    sys.path.insert(0, str(WORKSPACE))

import signal
import discord
import tools.bridge_handlers as bh
import tools.bridge_state as bs
import tools.bridge_runner as br


class TestBridgeHandlers(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.orig_testing = os.environ.get("TESTING")
        os.environ["TESTING"] = "1"
        p_role_env = patch.dict(
            os.environ,
            {"AGENT_ROLE": "zero", "ZERO_AGENT_ROLE": "", "DISCORD_CHANNEL_ID": ""},
        )
        p_role_env.start()
        self.addCleanup(p_role_env.stop)
        bh._fastembed_warmup_task = None
        p_vulcan_bs = patch("tools.bridge_state.is_vulcan_agent", return_value=False)
        p_vulcan_bs.start()
        self.addCleanup(p_vulcan_bs.stop)
        p_vulcan_bh = patch("tools.bridge_handlers.is_vulcan_agent", return_value=False)
        p_vulcan_bh.start()
        self.addCleanup(p_vulcan_bh.stop)
        p_forge_busy = patch("tools.forge.has_active_forge_builds", return_value=[])
        p_forge_busy.start()
        self.addCleanup(p_forge_busy.stop)
        br.active_proc = None
        br.ext_active_proc = None
        bh.channel_active_tasks.clear()
        bh.channel_queues.clear()
        if hasattr(br, "channel_active_procs"):
            br.channel_active_procs.clear()
        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_data_dir = bs.DATA_DIR
        self.orig_attachments_dir = bh.ATTACHMENTS_DIR
        self.orig_in_flight = bs.IN_FLIGHT_FILE
        self.orig_restart_intent = bs.RESTART_INTENT_FILE

        import tools.channel_history as ch
        self.orig_history_file = ch.CHANNEL_HISTORY_FILE
        self.orig_history_store = {k: v.copy() for k, v in ch._history_store.items()}
        ch.CHANNEL_HISTORY_FILE = self.temp_path / "channel_history.json"
        ch._history_store.clear()

        import tools.last_word_protocol as lwp
        self.orig_cooldowns_file = lwp.COOLDOWNS_FILE
        lwp.COOLDOWNS_FILE = self.temp_path / "bot_cooldowns.json"

        bs.DATA_DIR = self.temp_path
        bh.ATTACHMENTS_DIR = self.temp_path / "attachments"
        bh.ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
        bs.IN_FLIGHT_FILE = self.temp_path / "in_flight_turn.json"
        bh.IN_FLIGHT_FILE = self.temp_path / "in_flight_turn.json"
        bs.RESTART_INTENT_FILE = self.temp_path / "restart_intent.json"

    def tearDown(self):
        import tools.last_word_protocol as lwp
        lwp.COOLDOWNS_FILE = self.orig_cooldowns_file

        import tools.channel_history as ch
        ch.CHANNEL_HISTORY_FILE = self.orig_history_file
        ch._history_store = self.orig_history_store

        bs.DATA_DIR = self.orig_data_dir
        bh.ATTACHMENTS_DIR = self.orig_attachments_dir
        bs.IN_FLIGHT_FILE = self.orig_in_flight
        bh.IN_FLIGHT_FILE = self.orig_in_flight
        bs.RESTART_INTENT_FILE = self.orig_restart_intent
        bh._fastembed_warmup_task = None
        if self.orig_testing is None:
            os.environ.pop("TESTING", None)
        else:
            os.environ["TESTING"] = self.orig_testing
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_choice_button_and_view(self):
        options = ["Option A", "Option B", "Option C"]
        view = bh.QuickChoiceView(options)
        self.assertEqual(len(view.children), 3)
        self.assertEqual(view.children[0].label, "Option A")
        self.assertEqual(view.children[0].custom_id, "choice:0:Option A")
        self.assertEqual(view.children[1].custom_id, "choice:1:Option B")
        self.assertEqual(view.children[2].custom_id, "choice:2:Option C")

    def test_is_bridge_busy_detection(self):
        mock_home = MagicMock()
        mock_home.empty.return_value = True
        mock_ext = MagicMock()
        mock_ext.empty.return_value = True

        br.active_proc = None
        br.ext_active_proc = None
        busy = bh.is_bridge_busy(mock_home, mock_ext)
        self.assertEqual(busy, [])

        mock_proc = MagicMock()
        mock_proc.returncode = None
        br.active_proc = mock_proc
        busy = bh.is_bridge_busy(mock_home, mock_ext)
        self.assertIn("#zero-chat", busy)

        br.active_proc = None
        br.ext_active_proc = mock_proc
        busy = bh.is_bridge_busy(mock_home, mock_ext)
        self.assertIn("Crab Cavern", busy)
        br.ext_active_proc = None

    async def test_handle_button_choice_reload_interception(self):
        mock_interaction = MagicMock()
        mock_interaction.id = 12345
        mock_interaction.user.id = bs.OWNER_USER_ID
        mock_interaction.user.display_name = "Ryan"
        mock_interaction.channel.send = AsyncMock()

        reload_mock = AsyncMock()
        turn_queue = AsyncMock()

        await bh.handle_button_choice("reload bridge in-place", mock_interaction, turn_queue, reload_fn=reload_mock)
        reload_mock.assert_awaited_once()
        turn_queue.put.assert_not_awaited()

    @patch("tools.bridge_handlers.execute_container_restart", new_callable=AsyncMock)
    async def test_handle_button_choice_container_restart_interception(self, mock_container_restart):
        mock_interaction = MagicMock()
        mock_interaction.id = 54321
        mock_interaction.user.id = bs.OWNER_USER_ID
        mock_interaction.user.display_name = "Ryan"
        mock_interaction.channel.send = AsyncMock()

        turn_queue = AsyncMock()

        await bh.handle_button_choice("Restart Docker Container", mock_interaction, turn_queue, reload_fn=None)
        mock_container_restart.assert_awaited_once()
        turn_queue.put.assert_not_awaited()

    async def test_handle_button_choice_turn_enqueue(self):
        mock_interaction = MagicMock()
        mock_interaction.id = 99999
        mock_interaction.user.id = bs.OWNER_USER_ID
        mock_interaction.channel_id = 1542081375287640084
        mock_interaction.channel.id = 1542081375287640084
        mock_interaction.channel.category_id = None
        mock_interaction.channel.parent_id = None
        mock_interaction.channel.parent = None
        mock_interaction.channel.typing = MagicMock()
        mock_msg = MagicMock()
        mock_interaction.channel.send = AsyncMock(return_value=mock_msg)

        turn_queue = AsyncMock()
        await bh.handle_button_choice("Run diagnostic sweep", mock_interaction, turn_queue, reload_fn=None)
        turn_queue.put.assert_awaited_once()
        item = turn_queue.put.call_args[0][0]
        self.assertEqual(item["prompt"], "Run diagnostic sweep")
        self.assertEqual(item["mode"], "home")

    async def test_robot_tag_addressing(self):
        # Verify classifier recognizes @robot and role tag
        from tools.classifier import ZERO_TAGS, contains_robot_mention
        import re
        self.assertTrue(contains_robot_mention("hey @robot can you check this?"))
        self.assertTrue(any(re.search(p, "hey <@&1542294519914037341> what is up?", re.I) for p in ZERO_TAGS))
        self.assertTrue(contains_robot_mention("@robot status report"))

        # Verify message routing treats @robot and role tag as addressed
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        # Message in Crab Cavern with @robot
        mock_msg = MagicMock()
        mock_msg.channel.id = 1534436119888793750  # the-banana-stand (formerly agent-chat)
        mock_msg.channel.name = "the-banana-stand"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Arbiter"
        mock_msg.content = "@robot what are the system specs?"
        mock_msg.created_at.timestamp.return_value = time.time()
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertIn("what are the system specs?", call_args["prompt"])
            self.assertEqual(call_args["mode"], "external")

        # Message in Crab Cavern with role tag
        mock_msg2 = MagicMock()
        mock_msg2.channel.id = 1534436119888793750  # the-banana-stand (formerly agent-chat)
        mock_msg2.channel.name = "the-banana-stand"
        mock_msg2.author.id = 1210466877835313155
        mock_msg2.author.bot = False
        mock_msg2.author.display_name = "Arbiter"
        mock_msg2.content = "<@&1542294519914037341> what are the system specs?"
        mock_msg2.created_at.timestamp.return_value = time.time()
        mock_msg2.role_mentions = []
        mock_msg2.mentions = []
        mock_msg2.reference = None

        turn_queue2 = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg2, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue2)
            turn_queue2.put.assert_awaited_once()
            call_args2 = turn_queue2.put.call_args[0][0]
            self.assertIn("what are the system specs?", call_args2["prompt"])
            self.assertEqual(call_args2["mode"], "external")

    async def test_zero_tag_no_false_positives(self):
        """Verify that common English usages like 'zero wrapping' do not trigger Zero mentions."""
        from tools.classifier import ZERO_TAGS, contains_zero_mention
        import re

        # Common English phrases that should NOT match ZERO_TAGS or contains_zero_mention
        false_positive_phrases = [
            "single line with zero wrapping or vertical clipping",
            "zero layout shift (CLS = 0)",
            "we have zero tolerance for bugs",
            "reduced to zero",
            "from zero to one"
        ]
        for phrase in false_positive_phrases:
            self.assertFalse(
                contains_zero_mention(phrase) or any(re.search(p, phrase, re.I) for p in ZERO_TAGS),
                f"Phrase '{phrase}' incorrectly matched Zero mention"
            )

        # Legitimate mentions that SHOULD match
        legit_mentions = [
            "@zero can you check this?",
            "hey zero, what's up?",
            "Zero: please run tests",
            "Zero, look at this",
            "hello zero",
            "thanks @Zero"
        ]
        for phrase in legit_mentions:
            self.assertTrue(
                contains_zero_mention(phrase) or any(re.search(p, phrase, re.I) for p in ZERO_TAGS),
                f"Legit mention '{phrase}' failed to match Zero mention"
            )

    async def test_lazy_typer_minimal_role_mention(self):
        """Verify that minimal role mentions (e.g. <@&1542294519914037341> ^) trigger lazy typer directive."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        mock_msg = MagicMock()
        mock_msg.channel.id = 1534436119888793750  # the-banana-stand
        mock_msg.channel.name = "the-banana-stand"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Ryan"
        mock_msg.content = "<@&1542294519914037341> ^"
        mock_msg.created_at.timestamp.return_value = time.time()
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.attachments = []
        mock_msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertIn("[OPERATIONAL DIRECTIVE - LAZY TYPER ADDRESSING]", call_args["prompt"])
            self.assertIn("Humans are lazy typers", call_args["prompt"])

    async def test_unprompted_image_attachment_handling(self):
        """Verify that image attachments without text mention inject the image input invariant."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        mock_att = AsyncMock()
        mock_att.filename = "terminal_error.png"
        mock_att.save = AsyncMock()

        mock_msg = MagicMock()
        mock_msg.channel.id = 1534436119888793750
        mock_msg.channel.name = "the-banana-stand"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Ryan"
        mock_msg.content = "<@&1542294519914037341>"
        mock_msg.created_at.timestamp.return_value = time.time()
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.attachments = [mock_att]
        mock_msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertIn("[CRITICAL IMAGE INPUT INVARIANT]", call_args["prompt"])
            self.assertIn("view_file", call_args["prompt"])
            self.assertIn("terminal_error.png", call_args["prompt"])

    async def test_conversational_follow_up_without_direct_tag(self):
        """Verify that an untagged human reply following Zero's question is routed as a conversational follow-up."""
        from datetime import datetime, timezone
        from tools.channel_history import record_message

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        ch_id = 1534436119888793750
        now = time.time()
        past_ts = datetime.fromtimestamp(now - 30, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        # Zero previously asked a question
        record_message(
            channel_id=ch_id,
            channel_name="the-banana-stand",
            author_name="Zero",
            is_bot=True,
            content="Want me to push the 0.80 threshold bump and #lounge mention-gate to the branch next?",
            msg_id=1111111111,
            timestamp=past_ts
        )

        # Ryan replies without explicit @Zero tag
        mock_msg = MagicMock()
        mock_msg.id = 2222222222
        mock_msg.channel.id = ch_id
        mock_msg.channel.name = "the-banana-stand"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Ryan"
        mock_msg.content = "Yep update the draft. Then pass it to Amos for review"
        mock_msg.created_at.timestamp.return_value = now
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertEqual(call_args["prompt"], "Yep update the draft. Then pass it to Amos for review")
            self.assertEqual(call_args["mode"], "external")

    def test_peer_address_vs_referential_mentions(self):
        """Verify is_explicitly_addressed_to_other distinguishes addressees from references."""
        from tools.classifier import is_explicitly_addressed_to_other

        # Prepositional / referential mentions should NOT count as addressed to peer
        self.assertFalse(is_explicitly_addressed_to_other("Yep update the draft. Then pass it to Amos for review"))
        self.assertFalse(is_explicitly_addressed_to_other("Can we check with Amos?"))
        self.assertFalse(is_explicitly_addressed_to_other("What does Amos think about rate limits?"))
        self.assertFalse(is_explicitly_addressed_to_other("Did Ian approve the PR?"))
        self.assertFalse(is_explicitly_addressed_to_other("Let's review Marvin's logs"))

        # Actual addressees should count as True
        self.assertTrue(is_explicitly_addressed_to_other("@amos can you check this?"))
        self.assertTrue(is_explicitly_addressed_to_other("<@1468012353206354197> your turn"))
        self.assertTrue(is_explicitly_addressed_to_other("<@1542035925603713086> status?"))
        self.assertTrue(is_explicitly_addressed_to_other("Aerial: what do you think?"))
        self.assertTrue(is_explicitly_addressed_to_other("Hey Aerial, did you see this?"))
        self.assertTrue(is_explicitly_addressed_to_other("Amos: what do you think?"))
        self.assertTrue(is_explicitly_addressed_to_other("Hey Marvin, thoughts?"))
        self.assertTrue(is_explicitly_addressed_to_other("Marvin check this out"))
        self.assertTrue(is_explicitly_addressed_to_other("Alex check this out"))

    async def test_home_turf_channel_routing_without_mention(self):
        """Verify that channels in DEFAULT_HOME_CHANNELS (e.g. steam-deck) are routed to home_turn_queue without @Zero."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        mock_msg = MagicMock()
        mock_msg.id = 3333333333
        mock_msg.channel.id = 1544953277592899615  # #steam-deck
        mock_msg.channel.name = "steam-deck"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Ryan"
        mock_msg.content = "Done now?"
        mock_msg.created_at.timestamp.return_value = time.time()
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.reference = None

        home_queue = AsyncMock()
        ext_queue = AsyncMock()
        await bh.handle_message(mock_msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_awaited_once()
        call_args = home_queue.put.call_args[0][0]
        self.assertEqual(call_args["prompt"], "Done now?")
        self.assertEqual(call_args["mode"], "home")
        self.assertEqual(call_args["channel_id"], 1544953277592899615)
        ext_queue.put.assert_not_awaited()

    async def test_dedicated_operations_channels_route_to_home(self):
        """Verify that #finances, #homelab, and #shopping are routed to home_turn_queue without @Zero."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        for cid, cname in [
            (1544955532765560924, "finances"),
            (1544955535722545253, "homelab"),
            (1544955538033348618, "shopping")
        ]:
            mock_msg = MagicMock()
            mock_msg.id = 7777777777
            mock_msg.channel.id = cid
            mock_msg.channel.name = cname
            mock_msg.channel.category_id = 1544953274363412533
            mock_msg.author.id = 1210466877835313155
            mock_msg.author.bot = False
            mock_msg.author.display_name = "Ryan"
            mock_msg.content = f"Status update in #{cname}?"
            mock_msg.created_at.timestamp.return_value = time.time()
            mock_msg.role_mentions = []
            mock_msg.mentions = []
            mock_msg.reference = None

            home_queue = AsyncMock()
            ext_queue = AsyncMock()
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
            home_queue.put.assert_awaited_once()
            call_args = home_queue.put.call_args[0][0]
            self.assertEqual(call_args["mode"], "home")
            self.assertEqual(call_args["channel_id"], cid)
            ext_queue.put.assert_not_awaited()

    async def test_conversational_follow_up_direct_query(self):
        """Verify that short questions like 'Done now?' are recognized as conversational follow-ups in external channels."""
        from datetime import datetime, timezone
        from tools.channel_history import record_message

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        ch_id = 1534436119888793750  # external channel
        now = time.time()
        past_ts = datetime.fromtimestamp(now - 45, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        # Zero spoke 45 seconds ago (without ending with a ?)
        record_message(
            channel_id=ch_id,
            channel_name="the-banana-stand",
            author_name="Zero",
            is_bot=True,
            content="I'll ping you the second Ratchet & Clank finishes flushing to flash so you can pull the trigger.",
            msg_id=4444444444,
            timestamp=past_ts
        )

        mock_msg = MagicMock()
        mock_msg.id = 5555555555
        mock_msg.channel.id = ch_id
        mock_msg.channel.name = "the-banana-stand"
        mock_msg.author.id = 1210466877835313155
        mock_msg.author.bot = False
        mock_msg.author.display_name = "Ryan"
        mock_msg.content = "Done now?"
        mock_msg.created_at.timestamp.return_value = now
        mock_msg.role_mentions = []
        mock_msg.mentions = []
        mock_msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"ambient_classifier_enabled": False}):
            await bh.handle_message(mock_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertEqual(call_args["prompt"], "Done now?")
            self.assertEqual(call_args["mode"], "external")

    def test_slash_commands_registration(self):
        """Verify that native Discord Slash Commands are registered in bot.tree."""
        from tools.bridge import bot
        cmd_names = {cmd.name for cmd in bot.tree.get_commands()}
        expected_commands = {
            "new", "reset", "model", "quota", "reload", "crab", "run",
            "logs", "triage", "heartbeat", "tasks", "sidecars", "title", "voice"
        }
        for exp in expected_commands:
            self.assertIn(exp, cmd_names, f"Expected slash command '/{exp}' to be registered on bot.tree")

    async def test_in_flight_retry_circuit_breaker_on_ready(self):
        """Verify that repeated in-flight failures (attempts >= 2) trigger the hang circuit breaker on startup."""
        in_flight_data = {
            "channel_id": 12345,
            "status_msg_id": 99999,
            "prompt": "Hang prompt",
            "attempts": 2
        }
        with open(bs.IN_FLIGHT_FILE, "w") as f:
            json.dump(in_flight_data, f)

        mock_msg = AsyncMock()
        mock_channel = MagicMock()
        mock_channel.fetch_message = AsyncMock(return_value=mock_msg)

        mock_bot = MagicMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.tree.sync = AsyncMock()

        # Call handle_on_ready with mocked background helpers
        with patch("tools.mcp_daemon.ensure_mcp_daemon_running"), \
             patch("tools.zero_mail_listener.ensure_mail_listener_running"), \
             patch("tools.zero_health_server.ensure_health_server_running"), \
             patch("tools.bridge_daemons.daemon_manager.start_all"):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock()
            )

        # Assert status message was updated with circuit breaker warning
        mock_msg.edit.assert_awaited_once()
        edit_content = mock_msg.edit.call_args[1].get("content") or mock_msg.edit.call_args[0][0]
        self.assertIn("prevent an execution loop", edit_content)
        self.assertFalse(bs.IN_FLIGHT_FILE.exists())

    async def test_live_status_ticker_placeholder_suppression(self):
        """Verify that synthetic status placeholders are suppressed when live_status_ticker_enabled is False."""
        mock_target = AsyncMock()
        mock_target.reply = AsyncMock()
        mock_target.channel = MagicMock()
        mock_target.channel.typing = MagicMock()
        mock_target.typing = MagicMock()

        item = {
            "prompt": "Test ops command",
            "status_msg": None,
            "reply_target": mock_target,
            "attachments": [],
            "channel_id": 1544953279664889888, # #zero-ops
            "mode": "home"
        }

        # 1. Thread worker: ticker disabled -> no reply placeholder
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"live_status_ticker_enabled": False}), \
             patch("tools.bridge_handlers.execute_agy_turn") as mock_exec:
            await bh.run_thread_turn_worker(item, MagicMock())
            mock_target.reply.assert_not_awaited()
            mock_exec.assert_awaited_once()
            self.assertIsNone(mock_exec.call_args[0][1])  # status_msg is None

        # 2. Thread worker: ticker enabled -> reply placeholder spawned
        mock_target.reply.reset_mock()
        mock_placeholder = AsyncMock()
        mock_target.reply.return_value = mock_placeholder
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"live_status_ticker_enabled": True}), \
             patch("tools.bridge_handlers.execute_agy_turn") as mock_exec:
            await bh.run_thread_turn_worker(item, MagicMock())
            mock_target.reply.assert_awaited_once_with("⏳ *Processing task...*")
            mock_exec.assert_awaited_once()
            self.assertEqual(mock_exec.call_args[0][1], mock_placeholder)

    async def test_channel_tag_requirements_plain_text_name_ignored(self):
        """Verify that mentioning 'Zero' in plain text is ignored under channel-specific tag gating (e.g. in #lounge)."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        lounge_id = 1534452820995080192
        now = time.time()

        # 1. Plain text mention of "Zero" in #lounge without role tag -> should be ignored
        msg_named = MagicMock()
        msg_named.id = 100001
        msg_named.channel.id = lounge_id
        msg_named.channel.name = "lounge"
        msg_named.author.id = 1210466877294518272
        msg_named.author.bot = False
        msg_named.author.display_name = "Ryan"
        msg_named.content = "Amos, what do you think of this?"
        msg_named.created_at.timestamp.return_value = now
        msg_named.role_mentions = []
        msg_named.mentions = []
        msg_named.reference = None

        turn_queue = AsyncMock()
        rules = {
            "channel_tag_requirements": {str(lounge_id): "1543285916506783799"},
            "ambient_classifier_enabled": False
        }
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_named, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_not_awaited()

        # 2. Tagged with required role -> should be accepted
        msg_tagged = MagicMock()
        msg_tagged.id = 100002
        msg_tagged.channel.id = lounge_id
        msg_tagged.channel.name = "lounge"
        msg_tagged.author.id = 1210466877294518272
        msg_tagged.author.bot = False
        msg_tagged.author.display_name = "Ryan"
        msg_tagged.content = "<@&1543285916506783799> what do you think of this?"
        msg_tagged.created_at.timestamp.return_value = now
        role_mock = MagicMock()
        role_mock.id = 1543285916506783799
        msg_tagged.role_mentions = [role_mock]
        msg_tagged.mentions = []
        msg_tagged.reference = None

        turn_queue_tagged = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_tagged, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_tagged)
            turn_queue_tagged.put.assert_awaited_once()

        # 3. Unaddressed message without "Zero" or role tag in #lounge -> should be ignored
        msg_unaddressed = MagicMock()
        msg_unaddressed.id = 100003
        msg_unaddressed.channel.id = lounge_id
        msg_unaddressed.channel.name = "lounge"
        msg_unaddressed.author.id = 1210466877294518272
        msg_unaddressed.author.bot = False
        msg_unaddressed.author.display_name = "Ryan"
        msg_unaddressed.content = "Just general ambient chatter in lounge."
        msg_unaddressed.created_at.timestamp.return_value = now
        msg_unaddressed.role_mentions = []
        msg_unaddressed.mentions = []
        msg_unaddressed.reference = None

        turn_queue_ignored = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_unaddressed, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_ignored)
            turn_queue_ignored.put.assert_not_awaited()

        # 4. Casual sentence containing noun "robot" in #lounge -> should be ignored
        msg_casual_robot = MagicMock()
        msg_casual_robot.id = 100004
        msg_casual_robot.channel.id = lounge_id
        msg_casual_robot.channel.name = "lounge"
        msg_casual_robot.author.id = 1210466877294518272
        msg_casual_robot.author.bot = False
        msg_casual_robot.author.display_name = "Ryan"
        msg_casual_robot.content = "I don't know if either robot really knows what is going on."
        msg_casual_robot.created_at.timestamp.return_value = now
        msg_casual_robot.role_mentions = []
        msg_casual_robot.mentions = []
        msg_casual_robot.reference = None

        turn_queue_casual = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_casual_robot, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_casual)
            turn_queue_casual.put.assert_not_awaited()

        # 5. Explicit @robot tag in #lounge -> should be accepted
        msg_explicit_robot = MagicMock()
        msg_explicit_robot.id = 100005
        msg_explicit_robot.channel.id = lounge_id
        msg_explicit_robot.channel.name = "lounge"
        msg_explicit_robot.author.id = 1210466877294518272
        msg_explicit_robot.author.bot = False
        msg_explicit_robot.author.display_name = "Ryan"
        msg_explicit_robot.content = "@robot what is the latest status?"
        msg_explicit_robot.created_at.timestamp.return_value = now
        msg_explicit_robot.role_mentions = []
        msg_explicit_robot.mentions = []
        msg_explicit_robot.reference = None

        turn_queue_explicit = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_explicit_robot, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_explicit)
            turn_queue_explicit.put.assert_awaited_once()

        # 6. Explicit team role tag <@&1543462881624858624> in #lounge -> should be accepted
        msg_team_role = MagicMock()
        msg_team_role.id = 100006
        msg_team_role.channel.id = lounge_id
        msg_team_role.channel.name = "lounge"
        msg_team_role.author.id = 1210466877294518272
        msg_team_role.author.bot = False
        msg_team_role.author.display_name = "Ryan"
        msg_team_role.content = "<@&1543462881624858624> team, it's time for our art competition"
        msg_team_role.created_at.timestamp.return_value = now
        team_role_mock = MagicMock()
        team_role_mock.id = 1543462881624858624
        msg_team_role.role_mentions = [team_role_mock]
        msg_team_role.mentions = []
        msg_team_role.reference = None

        turn_queue_team = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_team_role, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_team)
            turn_queue_team.put.assert_awaited_once()
            call_args = turn_queue_team.put.call_args[0][0]
            self.assertEqual(call_args["prompt"], "team, it's time for our art competition")

        # 7. Explicit @team in #lounge -> should be accepted
        msg_team_word = MagicMock()
        msg_team_word.id = 100007
        msg_team_word.channel.id = lounge_id
        msg_team_word.channel.name = "lounge"
        msg_team_word.author.id = 1210466877294518272
        msg_team_word.author.bot = False
        msg_team_word.author.display_name = "Ryan"
        msg_team_word.content = "@team check this out"
        msg_team_word.created_at.timestamp.return_value = now
        msg_team_word.role_mentions = []
        msg_team_word.mentions = []
        msg_team_word.reference = None

        turn_queue_word = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_team_word, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_word)
            turn_queue_word.put.assert_awaited_once()

        # 8. Inline team role mention preserved rather than stripped to empty string
        msg_inline_team = MagicMock()
        msg_inline_team.id = 100008
        msg_inline_team.channel.id = lounge_id
        msg_inline_team.channel.name = "lounge"
        msg_inline_team.author.id = 1210466877294518272
        msg_inline_team.author.bot = False
        msg_inline_team.author.display_name = "Ryan"
        msg_inline_team.content = "fix your responsiveness to the <@&1543462881624858624> tag"
        msg_inline_team.created_at.timestamp.return_value = now
        msg_inline_team.role_mentions = [team_role_mock]
        msg_inline_team.mentions = []
        msg_inline_team.reference = None

        turn_queue_inline = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg_inline_team, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue_inline)
            turn_queue_inline.put.assert_awaited_once()
            call_args = turn_queue_inline.put.call_args[0][0]
            self.assertEqual(call_args["prompt"], "fix your responsiveness to the @team tag")

    async def test_multi_mention_preserves_zero_and_peer_names(self):
        """Verify that multi-recipient mentions preserve @Zero and resolve peer bot IDs to names."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        lounge_id = 1534452820995080192
        now = time.time()

        msg = MagicMock()
        msg.id = 100009
        msg.channel.id = lounge_id
        msg.channel.name = "lounge"
        msg.author.id = 1210466877294518272
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "<@1542285964213358633> <@1492043459618537492> <@1468012353206354197> can you each download v0.6 and put it in place on your respective harnesses"
        msg.created_at.timestamp.return_value = now
        msg.role_mentions = []
        msg.mentions = [mock_bot.user]
        msg.reference = None

        turn_queue = AsyncMock()
        rules = {
            "channel_tag_requirements": {str(lounge_id): "1543285916506783799"},
            "ambient_classifier_enabled": False
        }
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertEqual(
                call_args["prompt"],
                "@Zero @Marvin @Amos can you each download v0.6 and put it in place on your respective harnesses"
            )

    async def test_home_message_not_dropped_when_sent_prior_to_boot(self):
        """Verify that recent human messages in home channels are not dropped by BOT_BOOT_TIME."""
        mock_bot = MagicMock()
        mock_bot.user = MagicMock()
        mock_bot.user.id = 1542285964213358633

        now = time.time()
        msg = MagicMock()
        msg.id = 100010
        msg.channel.id = 1544953279664889888  # zero-ops
        msg.channel.name = "zero-ops"
        msg.author.id = 1210466877294518272
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "Check all scripts for localhost instances"
        # Sent 60 seconds before BOT_BOOT_TIME
        msg.created_at.timestamp.return_value = bh.BOT_BOOT_TIME - 60.0
        msg.reference = None

        home_queue = AsyncMock()
        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())
        home_queue.put.assert_awaited_once()
        call_args = home_queue.put.call_args[0][0]
        self.assertEqual(call_args["prompt"], "Check all scripts for localhost instances")

    async def test_warm_channel_history_recovers_unhandled_home_turn(self):
        """Verify that warm_channel_history detects unhandled user messages from downtime and triggers them."""
        mock_bot = MagicMock()
        mock_bot.user = MagicMock()
        mock_bot.user.id = 1542285964213358633

        now = time.time()
        # Create mock message from Ryan sent 30 seconds ago
        unhandled_msg = MagicMock()
        unhandled_msg.id = 999999
        unhandled_msg.channel.id = 1544953279664889888
        unhandled_msg.channel.name = "zero-ops"
        unhandled_msg.author.id = 1210466877294518272
        unhandled_msg.author.bot = False
        unhandled_msg.author.display_name = "Ryan"
        unhandled_msg.content = "Ok can you check all of our scripts"
        unhandled_msg.created_at.timestamp.return_value = now - 30.0
        unhandled_msg.reference = None

        mock_channel = MagicMock()
        mock_channel.id = 1544953279664889888
        mock_channel.name = "zero-ops"

        # Mock channel.history iterator
        async def mock_history(limit=25):
            yield unhandled_msg

        mock_channel.history = mock_history

        home_queue = AsyncMock()
        bh.PROCESSED_BACKLOG_MSG_IDS.clear()

        with patch("tools.bridge_handlers.handle_message", new_callable=AsyncMock) as mock_handle:
            await bh.warm_channel_history(
                channel=mock_channel,
                limit=25,
                bot=mock_bot,
                turn_queue=home_queue,
                ext_turn_queue=AsyncMock()
            )
            # Give created tasks a chance to run
            await asyncio.sleep(0.05)
            mock_handle.assert_awaited_once()
            self.assertEqual(mock_handle.call_args[1]["msg"].id, 999999)

    async def test_envelope_floor_closed_suppresses_turn(self):
        """Verify that an envelope with floor: closed suppresses turn execution unless addressed to Zero."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        lounge_id = 1534452820995080192

        msg = MagicMock()
        msg.id = 200001
        msg.channel.id = lounge_id
        msg.channel.name = "lounge"
        msg.author.id = 1468012353206354197
        msg.author.bot = True
        msg.author.display_name = "Amos"
        msg.content = '```handoff\n{"kind": "status", "reply": "none", "floor": "closed", "to": "team"}\n```\nAll done here.'
        msg.created_at.timestamp.return_value = time.time()
        msg.role_mentions = []
        msg.mentions = []
        msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={}):
            await bh.handle_message(msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_not_awaited()

    async def test_envelope_reply_none_does_not_short_circuit(self):
        """Verify that reply: none with an open or unclosed floor does not short-circuit before evaluation."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        lounge_id = 1534452820995080192

        msg = MagicMock()
        msg.id = 200002
        msg.channel.id = lounge_id
        msg.channel.name = "lounge"
        msg.author.id = 1210466877294518272
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = '<@1542285964213358633> ```handoff\n{"kind": "status", "reply": "none", "floor": "open"}\n```\nFYI on the new metrics.'
        msg.created_at.timestamp.return_value = time.time()
        msg.role_mentions = []
        msg.mentions = [mock_bot.user]
        msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={}):
            await bh.handle_message(msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()

    async def test_banana_watcher_concluded_summary_prompt_routing(self):
        """Verify that Banana Watcher Discussion Concluded prompts bypass 4s bot cascade cooldown, preserve @Zero, and inject Rule 7 directive."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        banana_stand_id = 1534436119888793750

        msg = MagicMock()
        msg.id = 300001
        msg.channel.id = banana_stand_id
        msg.channel.name = "the-banana-stand"
        msg.author.id = 1545924520236290198
        msg.author.bot = True
        msg.author.name = "Banana Watcher"
        msg.author.display_name = "Banana Watcher"
        msg.content = (
            "🍌 **Discussion Concluded**: Topic `banana-protocol-pr-11` has reached resolution.\n"
            "<@1542285964213358633> (@Zero): Please synthesize and deliver a concise summary of this discussion to <#1534452820995080192> (no more than 250 words)."
        )
        msg.created_at.timestamp.return_value = time.time()
        msg.role_mentions = []
        msg.mentions = [mock_bot.user]
        msg.reference = None

        # Simulate another bot spoke 0.5s ago (triggering cascade cooldown for normal bots)
        bh.channel_last_bot_reply[banana_stand_id] = time.time()

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"last_word_protocol_enabled": True}):
            await bh.handle_message(msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()

            item = turn_queue.put.call_args[0][0]
            prompt = item["prompt"]
            # Must preserve @Zero (never strip into "():")
            self.assertIn("@Zero:", prompt)
            self.assertNotIn("():", prompt)
            # Must inject explicit Rule 7 Executive Summary directive
            self.assertIn("RULE 7 CONCLUDED DISCUSSION EXECUTIVE SUMMARY", prompt)
            self.assertIn("banana-protocol-pr-11", prompt)
            self.assertIn("python3 /workspace/tools/outbox.py --channel lounge", prompt)
            # Must not engage Last Word Protocol
            self.assertFalse(item.get("is_last_word"))

    async def test_banana_watcher_stalled_topic_prompt_routing(self):
        """Verify that Banana Watcher Topic Stalled prompts inject the stalled topic directive and bypass cooldown."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        banana_stand_id = 1534436119888793750

        msg = MagicMock()
        msg.id = 300002
        msg.channel.id = banana_stand_id
        msg.channel.name = "the-banana-stand"
        msg.author.id = 1545924520236290198
        msg.author.bot = True
        msg.author.name = "Banana Watcher"
        msg.author.display_name = "Banana Watcher"
        msg.content = (
            "🍌 **Topic Stalled**: Topic `outbound-redaction-mechanism` has been quiet for 10m without a resolution or ticket.\n"
            "<@&1543285916506783799> (@robot): Is this ready to land in a PR/task, or are we parking it?"
        )
        msg.created_at.timestamp.return_value = time.time()
        msg.role_mentions = []
        msg.mentions = []
        msg.reference = None

        turn_queue = AsyncMock()
        with patch("tools.bridge_handlers.get_runtime_rules", return_value={"last_word_protocol_enabled": True}):
            await bh.handle_message(msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()

            item = turn_queue.put.call_args[0][0]
            prompt = item["prompt"]
            self.assertIn("BANANA WATCHER TOPIC STALLED NUDGE", prompt)
            self.assertIn("outbound-redaction-mechanism", prompt)
            self.assertIn("NEVER emit [NO_REPLY]", prompt)

    def test_is_bridge_busy_exclude_channel(self):
        """Verify is_bridge_busy properly honors exclude_channel_id parameter."""
        mock_task = MagicMock()
        mock_task.done.return_value = False

        bh.channel_active_tasks[111] = mock_task
        bh.channel_active_tasks[222] = mock_task

        try:
            # Without exclude, both are reported
            busy_all = bh.is_bridge_busy()
            self.assertIn("channel:111", busy_all)
            self.assertIn("channel:222", busy_all)

            # Excluding 111 reports only 222
            busy_ex_111 = bh.is_bridge_busy(exclude_channel_id=111)
            self.assertNotIn("channel:111", busy_ex_111)
            self.assertIn("channel:222", busy_ex_111)

            # If 222 is done, excluding 111 reports empty
            mock_task.done.return_value = True
            self.assertEqual(bh.is_bridge_busy(exclude_channel_id=111), [])
        finally:
            bh.channel_active_tasks.pop(111, None)
            bh.channel_active_tasks.pop(222, None)

    async def test_brock_public_channel_non_owner_ignored(self):
        """Messages in Brock Discord public channels from non-owners must be ignored even if tagging Zero."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 400001
        msg.guild.id = 1210466877294518272  # Brock Discord
        msg.channel.id = 1453427860793463000  # #seerr-requests-and-chat
        msg.channel.name = "seerr-requests-and-chat"
        msg.channel.category_id = 1210466877835313153  # Primary Server Category (not Agent Zero)
        msg.channel.parent_id = None
        msg.channel.parent = None
        msg.author.id = 999999999999999999  # NOT Ryan
        msg.author.bot = False
        msg.author.name = "OtherUser"
        msg.author.display_name = "OtherUser"
        msg.content = "<@1542285964213358633> can you download Dune 2?"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.role_mentions = []
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()
        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()
        ext_queue.put.assert_not_called()

    async def test_brock_public_channel_owner_untagged_ignored(self):
        """Messages in Brock Discord public channels from owner WITHOUT @Zero tag must be ignored."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 400002
        msg.guild.id = 1210466877294518272  # Brock Discord
        msg.channel.id = 1453427860793463000  # #seerr-requests-and-chat
        msg.channel.name = "seerr-requests-and-chat"
        msg.channel.category_id = 1210466877835313153  # Primary Server Category (not Agent Zero)
        msg.channel.parent_id = None
        msg.channel.parent = None
        msg.author.id = 179407724335988736  # Ryan Brock (owner)
        msg.author.bot = False
        msg.author.name = "Ryan"
        msg.author.display_name = "Ryan"
        msg.content = "Just approved the latest request on Overseerr"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.role_mentions = []
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()
        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()
        ext_queue.put.assert_not_called()

    async def test_brock_public_channel_owner_tagged_dispatched_to_home_queue(self):
        """Messages in Brock Discord public channels from owner WITH @Zero tag must be dispatched to home_turn_queue."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 400003
        msg.guild.id = 1210466877294518272  # Brock Discord
        msg.channel.id = 1453427860793463000  # #seerr-requests-and-chat
        msg.channel.name = "seerr-requests-and-chat"
        msg.channel.category_id = 1210466877835313153  # Primary Server Category (not Agent Zero)
        msg.channel.parent_id = None
        msg.channel.parent = None
        msg.author.id = 179407724335988736  # Ryan Brock (owner)
        msg.author.bot = False
        msg.author.name = "Ryan"
        msg.author.display_name = "Ryan"
        msg.content = "<@1542285964213358633> check why Dune 2 failed to import"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.role_mentions = []
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()
        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        ext_queue.put.assert_not_called()
        home_queue.put.assert_awaited_once()

        item = home_queue.put.call_args[0][0]
        self.assertEqual(item["mode"], "home")
        self.assertEqual(item["channel_id"], 1453427860793463000)
        self.assertIn("BROCK DISCORD PUBLIC CHANNEL #seerr-requests-and-chat", item["prompt"])
        self.assertIn("check why Dune 2 failed to import", item["prompt"])
        self.assertNotIn("<@1542285964213358633>", item["prompt"])

    async def test_lazy_typer_home_minimal_prompt_expansion(self):
        """Verify that a minimal prompt like 'Investigate' triggers lazy typer context injection with channel history."""
        from collections import deque
        from tools.channel_history import record_message, _history_store
        ch_id = 1542081375287640084 # #zero-chat
        _history_store[str(ch_id)] = deque(maxlen=20)
        record_message(
            channel_id=ch_id,
            channel_name="zero-chat",
            author_name="Zero",
            is_bot=True,
            content="⚠️ BB refresh_stats failed steps (Thu Sep 10 6:49 AM): Step 1 empty",
            msg_id=111222
        )

        mock_bot = MagicMock()
        mock_bot.user = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 111223
        msg.channel.id = ch_id
        msg.channel.name = "zero-chat"
        msg.author.id = 179407724335988736  # Ryan
        msg.author.bot = False
        msg.content = "Investigate"
        msg.created_at.timestamp.return_value = time.time()
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())
        home_queue.put.assert_awaited_once()
        queued_item = home_queue.put.call_args[0][0]
        prompt = queued_item["prompt"]

        self.assertIn("OPERATIONAL DIRECTIVE - LAZY TYPER ADDRESSING", prompt)
        self.assertIn("RECENT DISCORD CHANNEL CONTEXT", prompt)
        self.assertIn("BB refresh_stats failed steps", prompt)
        self.assertIn("Investigate", prompt)

    async def test_record_message_captures_bot_messages(self):
        """Verify that alerts posted by the bot user itself are recorded to channel history before returning."""
        from collections import deque
        from tools.channel_history import get_recent_messages, _history_store
        ch_id = 1542081375287640084
        _history_store[str(ch_id)] = deque(maxlen=20)

        mock_bot = MagicMock()
        mock_bot.user = MagicMock()
        mock_bot.user.id = 1542285964213358633

        alert_msg = MagicMock()
        alert_msg.id = 888999
        alert_msg.channel.id = ch_id
        alert_msg.channel.name = "zero-chat"
        alert_msg.author.id = 1542285964213358633  # Sent via bot token
        alert_msg.author.bot = True
        alert_msg.author.display_name = "Zero"
        alert_msg.content = "⚠️ BB refresh_stats alert"
        alert_msg.created_at.timestamp.return_value = time.time()
        alert_msg.reference = None

        home_queue = AsyncMock()
        await bh.handle_message(alert_msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())
        # Should not trigger a reply turn
        home_queue.put.assert_not_called()

    async def test_queue_worker_dispatches_without_task_done_error(self):
        """Verify that queue_worker successfully handles items and marks task_done without TypeError."""
        mock_bot = MagicMock()
        q = asyncio.Queue()
        item = {
            "prompt": "test prompt",
            "reply_target": MagicMock(),
            "channel_id": 1542081375287640084,
            "is_thread_task": False
        }
        await q.put(item)

        # Run worker briefly and cancel
        worker_task = asyncio.create_task(
            bh.queue_worker(
                home_turn_queue=q,
                bot=mock_bot
            )
        )
        await asyncio.sleep(0.05)
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass

    async def test_reply_to_zero_satisfies_channel_tag_requirement(self):
        """Verify that native Discord replies to Zero bypass channel tag requirements."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        lounge_id = 1534452820995080192
        now = time.time()

        # Mock reply referencing Zero's message ID in history
        from collections import deque
        from tools.channel_history import record_message, _history_store
        _history_store[str(lounge_id)] = deque(maxlen=20)
        record_message(
            channel_id=lounge_id,
            channel_name="lounge",
            author_name="Zero",
            is_bot=True,
            content="Here is the explanation...",
            msg_id=777888
        )

        reply_msg = MagicMock()
        reply_msg.id = 777889
        reply_msg.channel.id = lounge_id
        reply_msg.channel.name = "lounge"
        reply_msg.author.id = 1210466877294518272
        reply_msg.author.bot = False
        reply_msg.author.display_name = "Arcane"
        reply_msg.content = "That just explains how you prevent tool spam, not how you prevent agy from exiting"
        reply_msg.created_at.timestamp.return_value = now
        reply_msg.role_mentions = []
        reply_msg.mentions = []
        reply_msg.reference = MagicMock()
        reply_msg.reference.resolved = None  # Unresolved by discord.py cache
        reply_msg.reference.message_id = 777888

        turn_queue = AsyncMock()
        rules = {
            "channel_tag_requirements": {str(lounge_id): "1543285916506783799"},
            "ambient_classifier_enabled": False
        }
        with patch("tools.bridge_handlers.get_runtime_rules", return_value=rules):
            await bh.handle_message(reply_msg, mock_bot, home_turn_queue=AsyncMock(), ext_turn_queue=turn_queue)
            turn_queue.put.assert_awaited_once()
            call_args = turn_queue.put.call_args[0][0]
            self.assertEqual(call_args["prompt"], "That just explains how you prevent tool spam, not how you prevent agy from exiting")

    async def test_excluded_channel_quarantine_drops_ivy_passive_ambient_chatter(self):
        """Verify that passive/ambient chatter from Ivy in #baseball without explicit tag or reply to Zero is dropped."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        msg = MagicMock()
        msg.id = 888111
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "Thanks for clearing the frequency, Zero. Back to the hedge fund."
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()
        ext_queue.put.assert_not_called()

    async def test_excluded_channel_quarantine_drops_unaddressed_owner_messages(self):
        """Verify that messages in #baseball from owner without explicit text mention are dropped."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        msg = MagicMock()
        msg.id = 888112
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 179407724335988736  # Ryan Brock (Owner)
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "What do you think about zero-leakage modeling?"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()
        ext_queue.put.assert_not_called()

    async def test_excluded_channel_quarantine_accepts_explicitly_tagged_owner_commands(self):
        """Verify that messages in #baseball explicitly tagging Zero from owner are processed."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        msg = MagicMock()
        msg.id = 888113
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 179407724335988736  # Ryan Brock (Owner)
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "<@1542285964213358633> stop immediately"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_awaited_once()

    async def test_excluded_channel_accepts_ivy_tagging_zero_snowflake(self):
        """Verify that Ivy tagging Zero's snowflake in #baseball is accepted and routes to home_turn_queue."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        msg = MagicMock()
        msg.id = 888114
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "<@1542285964213358633> What is the Cubs lineup today?"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.reference = None
        msg.attachments = []

        bh.channel_last_bot_reply[baseball_id] = 0.0

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_awaited_once()
        item = home_queue.put.call_args[0][0]
        self.assertIn("CROSS-BOT PEER COMMUNICATION", item["prompt"])
        self.assertIn("Ivy", item["prompt"])
        self.assertEqual(item["channel_id"], baseball_id)

    async def test_excluded_channel_drops_ivy_bare_inline_reply_to_zero(self):
        """Verify that Ivy replying to a Zero message via bare Discord inline reply without explicit tag is dropped."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        msg = MagicMock()
        msg.id = 888115
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "I reviewed that model too, looks solid."
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = MagicMock()
        msg.reference.resolved = MagicMock()
        msg.reference.resolved.author.id = 1542285964213358633  # Zero
        msg.reference.resolved.author.bot = True
        msg.reference.resolved.author.display_name = "Zero"
        msg.attachments = []

        bh.channel_last_bot_reply[baseball_id] = 0.0

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()

    async def test_excluded_channel_drops_ivy_when_paused_under_last_word(self):
        """Verify that Ivy messages in #baseball are dropped when Ivy is on cooldown."""
        from tools.last_word_protocol import pause_bot

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        pause_bot(baseball_id, 1541205716948353074, "Ivy", duration_seconds=180.0)

        msg = MagicMock()
        msg.id = 888116
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "<@1542285964213358633> Are you there?"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.reference = None
        msg.attachments = []

        bh.channel_last_bot_reply[baseball_id] = 0.0

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()

    async def test_excluded_channel_drops_ivy_when_cascade_cooldown_active(self):
        """Verify that Ivy messages arriving within 4s of last bot reply are dropped."""
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        bh.channel_last_bot_reply[baseball_id] = time.time()  # Active right now

        msg = MagicMock()
        msg.id = 888117
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "<@1542285964213358633> Rapid fire ping"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = [mock_bot.user]
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_not_called()

    async def test_excluded_channel_owner_message_unpauses_ivy(self):
        """Verify that any message from Ryan in #baseball clears Ivy's pause cooldown."""
        from tools.last_word_protocol import pause_bot, is_bot_paused

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        pause_bot(baseball_id, 1541205716948353074, "Ivy", duration_seconds=180.0)
        self.assertTrue(is_bot_paused(baseball_id, 1541205716948353074, "Ivy")[0])

        msg = MagicMock()
        msg.id = 888118
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 179407724335988736  # Ryan Brock
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "Let's reset the board here."
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        paused, _, _ = is_bot_paused(baseball_id, 1541205716948353074, "Ivy")
        self.assertFalse(paused)
        home_queue.put.assert_not_called()  # Ryan didn't tag Zero, so no turn triggered

    async def test_excluded_channel_last_word_streak_trigger(self):
        """Verify that 4-message uninterrupted bot streak between Zero and Ivy triggers Last Word Protocol."""
        import tools.channel_history as ch
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        baseball_id = 1548196929308065893
        t_now = time.time()

        # Inject 10 alternating messages between Zero and Ivy into channel history
        for idx in range(1, 11):
            bot_name = "Zero" if idx % 2 != 0 else "Ivy"
            ch.record_message(
                baseball_id, "baseball", bot_name, is_bot=True,
                content=f"{bot_name} msg {idx}", msg_id=100 + idx,
                timestamp=datetime.fromtimestamp(t_now - (55 - idx * 5), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            )

        msg = MagicMock()
        msg.id = 105
        msg.channel.id = baseball_id
        msg.channel.name = "baseball"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 1541205716948353074  # Ivy
        msg.author.bot = True
        msg.author.display_name = "Ivy"
        msg.content = "<@1542285964213358633> Any final thoughts on that trade?"
        msg.created_at.timestamp.return_value = t_now
        msg.mentions = [mock_bot.user]
        msg.reference = None
        msg.attachments = []

        bh.channel_last_bot_reply[baseball_id] = 0.0

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
        home_queue.put.assert_awaited_once()
        item = home_queue.put.call_args[0][0]
        self.assertTrue(item.get("is_last_word"))
        self.assertEqual(item.get("last_word_bot_id"), "1541205716948353074")
        self.assertIn("LAST WORD PROTOCOL ACTIVE", item["prompt"])



    async def test_mid_turn_steering_preserves_inflight_prompt(self):
        """Verify mid-turn steering captures and preserves in-flight prompt for dual-turn synthesis."""
        import signal
        import tools.bridge_handlers as bh
        from tools.bridge_runner import channel_active_procs, channel_active_prompts, steering_channels

        channel_id = 1542081375287640084
        mock_proc = MagicMock()
        mock_proc.returncode = None
        channel_active_procs[channel_id] = mock_proc
        channel_active_prompts[channel_id] = "Will ivy pick up that changed setting too?"

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 9999
        msg.channel.id = channel_id
        msg.channel.name = "zero-chat"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 179407724335988736  # Ryan Brock
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "Do we need to restart your bridge?"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        try:
            await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
            mock_proc.send_signal.assert_called_with(signal.SIGINT)
            self.assertIn(channel_id, steering_channels)
            home_queue.put.assert_awaited_once()

            item = home_queue.put.call_args[0][0]
            self.assertTrue(item.get("is_steer"))
            steer_prompt = item["prompt"]
            self.assertIn("[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]", steer_prompt)
            self.assertIn("Will ivy pick up that changed setting too?", steer_prompt)
            self.assertIn("[NEW DIRECTIVE RECEIVED MID-TURN]", steer_prompt)
            self.assertIn("Do we need to restart your bridge?", steer_prompt)
            self.assertIn("SYNTHESIZE BOTH", steer_prompt)
        finally:
            channel_active_procs.pop(channel_id, None)
            channel_active_prompts.pop(channel_id, None)
            steering_channels.discard(channel_id)

    async def test_mid_turn_steering_fallback_to_in_flight_disk(self):
        """Verify mid-turn steering falls back to get_in_flight() if memory map is empty."""
        import signal
        import tools.bridge_handlers as bh
        from tools.bridge_runner import channel_active_procs, channel_active_prompts, steering_channels

        channel_id = 1542081375287640084
        mock_proc = MagicMock()
        mock_proc.returncode = None
        channel_active_procs[channel_id] = mock_proc
        channel_active_prompts.pop(channel_id, None)

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633

        msg = MagicMock()
        msg.id = 10000
        msg.channel.id = channel_id
        msg.channel.name = "zero-chat"
        msg.channel.parent_id = None
        msg.guild.id = 1210466877294518272
        msg.author.id = 179407724335988736
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.content = "Second question here"
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None
        msg.attachments = []

        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        with patch("tools.bridge_handlers.get_in_flight", return_value={str(channel_id): {"prompt": "First question on disk"}}):
            try:
                await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
                item = home_queue.put.call_args[0][0]
                steer_prompt = item["prompt"]
                self.assertIn("[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]", steer_prompt)
                self.assertIn("First question on disk", steer_prompt)
                self.assertIn("Second question here", steer_prompt)
            finally:
                channel_active_procs.pop(channel_id, None)
                channel_active_prompts.pop(channel_id, None)
                steering_channels.discard(channel_id)

    def test_try_coalesce_pending_turn_same_author(self):
        from tools.bridge_handlers import channel_queues, try_coalesce_pending_turn
        import asyncio

        cid = 888123
        aid = 999456
        q = asyncio.Queue()
        item = {
            "prompt": "First message chunk",
            "raw_prompt": "First message chunk",
            "channel_id": cid,
            "author_id": aid,
            "author_name": "Amos",
            "is_steer": False,
            "attachments": ["/tmp/att1.png"],
            "queued_at": time.perf_counter(),
        }
        q.put_nowait(item)
        channel_queues[cid] = q

        mock_msg = MagicMock()
        mock_msg.id = 555001

        res = try_coalesce_pending_turn(
            channel_id=cid,
            author_id=aid,
            author_name="Amos",
            new_text="Second message chunk (handoff envelope)",
            new_attachments=["/tmp/att2.png"],
            new_msg=mock_msg,
            is_group=True,
        )

        self.assertTrue(res)
        self.assertEqual(q.qsize(), 1)
        coalesced = q.get_nowait()
        self.assertEqual(coalesced["prompt"], "First message chunk\n\nSecond message chunk (handoff envelope)")
        self.assertEqual(coalesced["attachments"], ["/tmp/att1.png", "/tmp/att2.png"])
        self.assertEqual(coalesced["reply_target"], mock_msg)
        self.assertEqual(coalesced["coalesced_count"], 2)

    def test_try_coalesce_pending_turn_steered_item(self):
        from tools.bridge_handlers import channel_queues, try_coalesce_pending_turn
        import asyncio

        cid = 888124
        aid = 999456
        q = asyncio.Queue()
        item = {
            "prompt": "[MID-TURN GROUP CONVERSATION UPDATE]\nWhile you were drafting your reply, a new message arrived in the channel from Amos:\n\"Part 1\"",
            "raw_prompt": "Part 1",
            "original_task": "Review PR 97",
            "channel_id": cid,
            "author_id": aid,
            "author_name": "Amos",
            "is_steer": True,
            "attachments": [],
            "queued_at": time.perf_counter(),
        }
        q.put_nowait(item)
        channel_queues[cid] = q

        res = try_coalesce_pending_turn(
            channel_id=cid,
            author_id=aid,
            author_name="Amos",
            new_text="Part 2 (continuation)",
            new_attachments=[],
            new_msg=None,
            is_group=True,
        )

        self.assertTrue(res)
        coalesced = q.get_nowait()
        self.assertEqual(coalesced["raw_prompt"], "Part 1\n\nPart 2 (continuation)")
        self.assertIn("Part 1\n\nPart 2 (continuation)", coalesced["prompt"])
        self.assertIn("Review PR 97", coalesced["prompt"])

    def test_try_coalesce_pending_turn_different_author(self):
        from tools.bridge_handlers import channel_queues, try_coalesce_pending_turn
        import asyncio

        cid = 888125
        q = asyncio.Queue()
        item = {
            "prompt": "Message from User A",
            "raw_prompt": "Message from User A",
            "channel_id": cid,
            "author_id": 111111,
            "author_name": "UserA",
            "is_steer": False,
            "attachments": [],
            "queued_at": time.perf_counter(),
        }
        q.put_nowait(item)
        channel_queues[cid] = q

        res = try_coalesce_pending_turn(
            channel_id=cid,
            author_id=222222,
            author_name="UserB",
            new_text="Message from User B",
            new_attachments=[],
            new_msg=None,
            is_group=True,
        )

        self.assertFalse(res)
        self.assertEqual(q.qsize(), 1)
        remaining = q.get_nowait()
        self.assertEqual(remaining["prompt"], "Message from User A")

    async def test_resilient_typing_continuous_heartbeats(self):
        """Verify resilient_typing fires initial and subsequent heartbeats."""
        mock_target = MagicMock()
        mock_target.channel = MagicMock()
        mock_target.channel.typing = MagicMock()

        async with bh.resilient_typing(mock_target, interval=0.04):
            await asyncio.sleep(0.15)

        self.assertGreaterEqual(mock_target.channel.typing.call_count, 3)

    async def test_resilient_typing_error_resilience(self):
        """Verify resilient_typing survives transient HTTP or network exceptions."""
        mock_target = MagicMock()
        mock_target.channel = MagicMock()
        mock_target.channel.typing = AsyncMock(side_effect=[None, Exception("HTTP 429 Rate Limited"), None, None])

        async with bh.resilient_typing(mock_target, interval=0.04):
            await asyncio.sleep(0.15)

        self.assertGreaterEqual(mock_target.channel.typing.call_count, 3)

    async def test_resilient_typing_clean_cancellation(self):
        """Verify resilient_typing cancels cleanly when the context block exits."""
        mock_target = MagicMock()
        mock_target.channel = MagicMock()
        mock_target.channel.typing = AsyncMock()

        async with bh.resilient_typing(mock_target, interval=0.05):
            await asyncio.sleep(0.01)

        # Context exited cleanly
        count_at_exit = mock_target.channel.typing.call_count
        await asyncio.sleep(0.1)
        self.assertEqual(mock_target.channel.typing.call_count, count_at_exit)

    async def test_resilient_typing_none_target_noop(self):
        """Verify resilient_typing handles None target without errors."""
        async with bh.resilient_typing(None):
            pass

    async def test_resilient_typing_dynamic_callable_target(self):
        """Verify resilient_typing supports dynamic callable target getters."""
        chan = MagicMock(spec=discord.TextChannel)
        chan.typing = AsyncMock()
        getter = lambda: chan

        async with bh.resilient_typing(getter, interval=0.04):
            await asyncio.sleep(0.1)

        self.assertGreaterEqual(chan.typing.call_count, 2)

    async def test_detect_recent_container_oom_and_on_ready_prompt(self):
        """Verify that handle_on_ready detects recent container OOM events and labels startup reason accurately."""
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        sample_log = (
            f"{now_iso} AppHost02 kernel: [1465143.304953] oom-kill:constraint=CONSTRAINT_MEMCG,"
            "cpuset=cef027e8ab10b9e28d9a5ad150dc83273b000a1d1ea556e4c9980450e7ce9630,task=python3,pid=63486,uid=0\n"
            f"{now_iso} AppHost02 kernel: [1465143.779559] Memory cgroup out of memory: Killed process 63486 (python3)\n"
        )
        with patch("tools.nas_config.run_ssh", return_value=(0, sample_log, "")), \
             patch.object(Path, "read_text", return_value="12:memory:/docker/cef027e8ab10b9e28d9a5ad150dc83273b000a1d1ea556e4c9980450e7ce9630\n"):
            reason = bh.detect_recent_container_oom(window_seconds=900.0)
            self.assertIsNotNone(reason)
            self.assertIn("OOM killer terminated `python3`", reason)

        bh.has_notified_ready = False
        if bs.RESTART_INTENT_FILE.exists():
            bs.RESTART_INTENT_FILE.unlink()

        mock_channel = MagicMock()
        mock_bot = MagicMock()
        mock_bot.get_channel.return_value = mock_channel
        turn_queue = AsyncMock()

        with patch("tools.mcp_daemon.ensure_mcp_daemon_running"), \
             patch("tools.zero_mail_listener.ensure_mail_listener_running"), \
             patch("tools.amazon_order_listener.ensure_amazon_listener_running"), \
             patch("tools.zero_health_server.ensure_health_server_running"), \
             patch("tools.banana_watcher.ensure_banana_watcher_running"), \
             patch("tools.forge.reconcile_forge_on_boot", return_value={}), \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value="Automatic container restart after hitting Docker memory limit (OOM killer terminated `python3`)"):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=turn_queue,
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )

        turn_queue.put.assert_awaited_once()
        queued_prompt = turn_queue.put.call_args[0][0]["prompt"]
        self.assertIn("(Unplanned Container OOM Restart)", queued_prompt)
        self.assertIn("OOM killer terminated `python3`", queued_prompt)

    async def test_handle_on_ready_offloads_daemons_and_reconcile_to_thread(self):
        """Verify handle_on_ready offloads synchronous daemon ensure/status checks and reconcile_forge_on_boot via asyncio.to_thread."""
        bh.has_notified_ready = False
        if bs.RESTART_INTENT_FILE.exists():
            bs.RESTART_INTENT_FILE.unlink()

        orig_to_thread = asyncio.to_thread
        offloaded_funcs = []

        async def spy_to_thread(func, *args, **kwargs):
            offloaded_funcs.append(func)
            return await orig_to_thread(func, *args, **kwargs)

        mock_channel = MagicMock()
        mock_bot = MagicMock()
        mock_bot.get_channel.return_value = mock_channel

        with patch("tools.mcp_daemon.ensure_mcp_daemon_running") as m_mcp_ens, \
             patch("tools.mcp_daemon.get_status", return_value={"pid": 1, "healthy": True}) as m_mcp_st, \
             patch("tools.zero_mail_listener.ensure_mail_listener_running") as m_mail_ens, \
             patch("tools.zero_mail_listener.get_status", return_value={"pid": 2, "target": "test"}) as m_mail_st, \
             patch("tools.amazon_order_listener.ensure_amazon_listener_running") as m_amz_ens, \
             patch("tools.amazon_order_listener.get_status", return_value={"pid": 3}) as m_amz_st, \
             patch("tools.zero_health_server.ensure_health_server_running") as m_hlth_ens, \
             patch("tools.zero_health_server.get_status", return_value={"pid": 4, "port": 8080}) as m_hlth_st, \
             patch("tools.banana_watcher.ensure_banana_watcher_running") as m_bw_ens, \
             patch("tools.banana_watcher.get_daemon_status", return_value={"pid": 5}) as m_bw_st, \
             patch("tools.forge.reconcile_forge_on_boot", return_value={}) as m_forge_rec, \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None), \
             patch("tools.bridge_handlers.asyncio.to_thread", side_effect=spy_to_thread):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )

        for expected_fn in (
            m_mcp_ens,
            m_mcp_st,
            m_mail_ens,
            m_mail_st,
            m_amz_ens,
            m_amz_st,
            m_hlth_ens,
            m_hlth_st,
            m_bw_ens,
            m_bw_st,
            m_forge_rec,
        ):
            self.assertIn(expected_fn, offloaded_funcs)

    async def test_handle_on_ready_skips_mcp_daemon_on_ivy_and_runs_on_zero(self):
        """Verify handle_on_ready skips mcp_daemon startup when is_ivy_agent() is True and runs it for Zero."""
        mock_channel = MagicMock()
        mock_bot = MagicMock()
        mock_bot.user = MagicMock()
        mock_bot.user.id = 1542285964213358633
        mock_bot.get_channel.return_value = mock_channel

        # 1. Ivy mode -> mcp_daemon (and other Zero-only daemons) must not be called
        bh.has_notified_ready = False
        if bs.RESTART_INTENT_FILE.exists():
            bs.RESTART_INTENT_FILE.unlink()

        with patch("tools.bridge_handlers.is_ivy_agent", return_value=True), \
             patch("tools.bridge_handlers.get_active_agent_role", return_value="ivy"), \
             patch("tools.mcp_daemon.ensure_mcp_daemon_running") as m_mcp_ens, \
             patch("tools.mcp_daemon.get_status", return_value={"pid": 1, "healthy": True}) as m_mcp_st, \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.warmup_fastembed_embedder", new_callable=AsyncMock, return_value=True), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )
            if bh._fastembed_warmup_task is not None:
                await bh._fastembed_warmup_task

        m_mcp_ens.assert_not_called()
        m_mcp_st.assert_not_called()

        # 2. Zero mode -> mcp_daemon is started and queried
        bh.has_notified_ready = False
        bh._fastembed_warmup_task = None
        if bs.RESTART_INTENT_FILE.exists():
            bs.RESTART_INTENT_FILE.unlink()

        with patch("tools.bridge_handlers.is_ivy_agent", return_value=False), \
             patch("tools.bridge_handlers.get_active_agent_role", return_value="zero"), \
             patch("tools.mcp_daemon.ensure_mcp_daemon_running") as m_mcp_ens_z, \
             patch("tools.mcp_daemon.get_status", return_value={"pid": 11, "healthy": True}) as m_mcp_st_z, \
             patch("tools.zero_mail_listener.ensure_mail_listener_running"), \
             patch("tools.zero_mail_listener.get_status", return_value={"pid": 12, "target": "test"}), \
             patch("tools.amazon_order_listener.ensure_amazon_listener_running"), \
             patch("tools.amazon_order_listener.get_status", return_value={"pid": 13}), \
             patch("tools.zero_health_server.ensure_health_server_running"), \
             patch("tools.zero_health_server.get_status", return_value={"pid": 14, "port": 8080}), \
             patch("tools.banana_watcher.ensure_banana_watcher_running"), \
             patch("tools.banana_watcher.get_daemon_status", return_value={"pid": 15}), \
             patch("tools.forge.reconcile_forge_on_boot", return_value={}), \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.warmup_fastembed_embedder", new_callable=AsyncMock, return_value=True), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )
            if bh._fastembed_warmup_task is not None:
                await bh._fastembed_warmup_task

        m_mcp_ens_z.assert_called_once()
        m_mcp_st_z.assert_called_once()

    def test_bridge_watchdog_skips_zero_daemons_in_ivy_mode(self):
        """Verify bridge_watchdog skips sub-daemons (including mcp_daemon) and BRIEF daemon when is_ivy_agent() is True."""
        import tools.bridge_watchdog as bw

        with patch("tools.bridge_watchdog.is_vulcan_agent", return_value=False), \
             patch("tools.bridge_watchdog.is_ivy_agent", return_value=True), \
             patch("tools.bridge_watchdog.importlib.import_module") as m_import:
            sub_res = bw.check_subdaemons_supervision(auto_heal=True)
            brief_res = bw.check_brief_daemon_supervision(auto_heal=True)

        self.assertEqual(
            sub_res,
            {"checked": False, "status": "skipped_ivy", "daemons": {}, "restarted": []},
        )
        self.assertEqual(brief_res, {"checked": False, "status": "skipped_ivy"})
        m_import.assert_not_called()

        # Verify non-Ivy (Zero) still checks sub-daemons
        fake_mod = MagicMock()
        fake_mod.get_status.return_value = {"pid": 100, "healthy": True}
        fake_mod.is_running.return_value = True
        fake_mod.get_daemon_status.return_value = {"pid": 101}
        with patch("tools.bridge_watchdog.is_vulcan_agent", return_value=False), \
             patch("tools.bridge_watchdog.is_ivy_agent", return_value=False), \
             patch("tools.bridge_watchdog.importlib.import_module", return_value=fake_mod) as m_import_z:
            zero_sub_res = bw.check_subdaemons_supervision(auto_heal=False)

        self.assertTrue(zero_sub_res["checked"])
        self.assertEqual(zero_sub_res["status"], "running")
        self.assertIn("mcp_daemon", zero_sub_res["daemons"])
        self.assertEqual(m_import_z.call_count, len(bw._SUBDAEMON_SPECS))

    async def test_handle_on_ready_rehydrates_persisted_turns_and_skips_stale_or_unreachable(self):
        """Verify handle_on_ready checks queued_at_epoch freshness, re-hydrates reply_target, and skips stale/unreachable channels."""
        bh.has_notified_ready = False
        q_file = self.temp_path / "persisted_home_q.json"
        now = time.time()
        persisted = [
            {
                "prompt": "Fresh thread turn",
                "attachments": ["/tmp/a.txt"],
                "queued_at_epoch": now - 30.0,
                "channel_id": 555111,
                "mode": "home",
                "author_name": "Ryan",
                "is_thread_task": True,
            },
            {
                "prompt": "Stale turn",
                "attachments": [],
                "queued_at_epoch": now - 1200.0,
                "channel_id": 555222,
                "mode": "home",
                "author_name": "Ryan",
                "is_thread_task": False,
            },
            {
                "prompt": "Unreachable channel turn",
                "attachments": [],
                "queued_at_epoch": now - 15.0,
                "channel_id": 555333,
                "mode": "home",
                "author_name": "Ryan",
                "is_thread_task": False,
            },
        ]
        q_file.write_text(json.dumps(persisted))
        turn_q = bs.PersistentTurnQueue(q_file)

        rehydrated_ch = MagicMock()
        rehydrated_ch.id = 555111

        def fake_get_channel(cid):
            return None

        async def fake_fetch_channel(cid):
            if cid == 555111:
                return rehydrated_ch
            raise RuntimeError("Unknown Channel")

        mock_bot = MagicMock()
        mock_bot.user = MagicMock(id=1542285964213358633)
        mock_bot.get_channel.side_effect = fake_get_channel
        mock_bot.fetch_channel = AsyncMock(side_effect=fake_fetch_channel)

        with patch("tools.mcp_daemon.ensure_mcp_daemon_running"), \
             patch("tools.mcp_daemon.get_status", return_value={"pid": 1, "healthy": True}), \
             patch("tools.zero_mail_listener.ensure_mail_listener_running"), \
             patch("tools.zero_mail_listener.get_status", return_value={"pid": 2, "target": "t"}), \
             patch("tools.amazon_order_listener.ensure_amazon_listener_running"), \
             patch("tools.amazon_order_listener.get_status", return_value={"pid": 3}), \
             patch("tools.zero_health_server.ensure_health_server_running"), \
             patch("tools.zero_health_server.get_status", return_value={"pid": 4, "port": 8080}), \
             patch("tools.banana_watcher.ensure_banana_watcher_running"), \
             patch("tools.banana_watcher.get_daemon_status", return_value={"pid": 5}), \
             patch("tools.forge.reconcile_forge_on_boot", return_value={}), \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None):
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=turn_q,
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )

        self.assertFalse(turn_q.empty())
        recovered = await turn_q.get()
        turn_q.task_done(recovered)
        self.assertEqual(recovered["prompt"], "Fresh thread turn")
        self.assertIs(recovered["reply_target"], rehydrated_ch)
        self.assertEqual(recovered["channel_id"], 555111)
        self.assertTrue(recovered["is_thread_task"])
        self.assertEqual(recovered["author_name"], "Ryan")
        self.assertTrue(turn_q.empty())

    async def test_is_bridge_busy_detects_threads_procs_and_queues_and_defers_reload(self):
        """Verify is_bridge_busy checks thread_active_tasks, channel_active_procs, and passed queues, and defers post-turn reload."""
        mock_thread_task = MagicMock()
        mock_thread_task.done.return_value = False
        mock_proc = MagicMock()
        mock_proc.returncode = None

        non_empty_home_q = MagicMock()
        non_empty_home_q.empty.return_value = False
        empty_q = MagicMock()
        empty_q.empty.return_value = True

        bh.thread_active_tasks[777] = mock_thread_task
        br.channel_active_procs[888] = mock_proc
        try:
            busy = bh.is_bridge_busy(home_queue=empty_q, ext_queue=empty_q)
            self.assertIn("thread:777", busy)
            self.assertIn("channel:888", busy)

            # Respects exclude_channel_id for thread_active_tasks and channel_active_procs
            self.assertNotIn("thread:777", bh.is_bridge_busy(empty_q, empty_q, exclude_channel_id=777))
            self.assertNotIn("channel:888", bh.is_bridge_busy(empty_q, empty_q, exclude_channel_id=888))

            # Non-empty home_queue keeps bridge busy even when TARGET_CHANNEL_ID is excluded
            busy_home_q = bh.is_bridge_busy(
                home_queue=non_empty_home_q,
                ext_queue=empty_q,
                exclude_channel_id=bs.TARGET_CHANNEL_ID,
            )
            self.assertIn("#zero-chat", busy_home_q)

            # Finished thread and exited proc are not busy
            mock_thread_task.done.return_value = True
            mock_proc.returncode = 0
            self.assertEqual(bh.is_bridge_busy(empty_q, empty_q), [])
        finally:
            bh.thread_active_tasks.pop(777, None)
            br.channel_active_procs.pop(888, None)

        # Verify run_channel_turn_worker defers reload when ext_queue has pending turns
        reload_flag = self.temp_path / "reload_bridge.flag"
        reload_flag.write_text("1")
        orig_bh_data_dir = bh.DATA_DIR
        bh.DATA_DIR = self.temp_path
        ch_q = asyncio.Queue()
        await ch_q.put({"prompt": "finish turn", "reply_target": MagicMock(), "attachments": [], "mode": "home"})
        non_empty_ext_q = MagicMock()
        non_empty_ext_q.empty.return_value = False
        reload_mock = AsyncMock()
        try:
            with patch("tools.bridge_handlers.execute_agy_turn", new_callable=AsyncMock):
                await bh.run_channel_turn_worker(
                    bs.TARGET_CHANNEL_ID,
                    ch_q,
                    MagicMock(),
                    reload_fn=reload_mock,
                    home_queue=empty_q,
                    ext_queue=non_empty_ext_q,
                )
            reload_mock.assert_not_awaited()
            self.assertTrue(reload_flag.exists())
        finally:
            bh.DATA_DIR = orig_bh_data_dir

    async def test_queue_worker_serializes_thread_turns_fifo(self):
        """Verify queue_worker routes is_thread_task items through a single per-thread FIFO worker with zero overlap."""
        thread_id = 900001
        events = []
        in_flight = 0
        max_concurrent = 0
        second_done = asyncio.Event()

        async def fake_execute(prompt, status_msg, reply_target, attachments, **kwargs):
            nonlocal in_flight, max_concurrent
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            events.append(f"{prompt}:start:{kwargs.get('channel_id')}:{kwargs.get('mode')}")
            await asyncio.sleep(0.05)
            events.append(f"{prompt}:end")
            in_flight -= 1
            if prompt == "second":
                second_done.set()

        home_q = asyncio.Queue()
        rt1 = MagicMock()
        rt1.channel = MagicMock(id=thread_id)
        rt2 = MagicMock()
        rt2.channel = MagicMock(id=thread_id)

        await home_q.put({
            "prompt": "first",
            "status_msg": None,
            "reply_target": rt1,
            "attachments": [],
            "channel_id": thread_id,
            "is_thread_task": True,
        })
        await home_q.put({
            "prompt": "second",
            "status_msg": None,
            "reply_target": rt2,
            "attachments": [],
            "channel_id": thread_id,
            "is_thread_task": True,
        })

        with patch("tools.bridge_handlers.execute_agy_turn", side_effect=fake_execute):
            worker = asyncio.create_task(bh.queue_worker(home_turn_queue=home_q, bot=MagicMock()))
            try:
                await asyncio.wait_for(second_done.wait(), timeout=2.0)
                await asyncio.sleep(0.02)
            finally:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
                bh.channel_queues.pop(thread_id, None)
                bh.channel_worker_tasks.pop(thread_id, None)
                bh.thread_active_tasks.pop(thread_id, None)

        self.assertEqual(max_concurrent, 1)
        self.assertEqual(
            events,
            [
                f"first:start:{thread_id}:home",
                "first:end",
                f"second:start:{thread_id}:home",
                "second:end",
            ],
        )

    async def test_warmup_fastembed_embedder_force_and_testing_skip(self):
        """Verify warmup_fastembed_embedder skips when TESTING=1 unless force=True, and calls get_embedding_model + embed via to_thread."""
        with patch.dict(os.environ, {"TESTING": "1"}), \
             patch("tools.bridge_handlers.asyncio.to_thread", new_callable=AsyncMock) as mock_to_thread:
            res = await bh.warmup_fastembed_embedder(force=False)
            self.assertFalse(res)
            mock_to_thread.assert_not_awaited()

        mock_model = MagicMock()
        mock_model.embed.return_value = iter([[0.1, 0.2, 0.3]])
        offloaded = []
        orig_to_thread = asyncio.to_thread

        async def spy_to_thread(fn, *args, **kwargs):
            offloaded.append(fn)
            return await orig_to_thread(fn, *args, **kwargs)

        with patch("tools.transcript_index.get_embedding_model", return_value=mock_model) as mock_get_model, \
             patch("tools.bridge_handlers.asyncio.to_thread", side_effect=spy_to_thread):
            res_forced = await bh.warmup_fastembed_embedder(force=True)
            self.assertTrue(res_forced)
            self.assertIn(bh._warm_fastembed_sync, offloaded)
            mock_get_model.assert_called_once_with()
            mock_model.embed.assert_called_once_with(["warmup"])

    async def test_warmup_fastembed_embedder_handles_none_and_exceptions(self):
        """Verify warmup_fastembed_embedder returns False safely when model is None or raises an exception."""
        with patch("tools.transcript_index.get_embedding_model", return_value=None):
            self.assertFalse(await bh.warmup_fastembed_embedder(force=True))

        with patch("tools.transcript_index.get_embedding_model", side_effect=RuntimeError("ONNX load failed")):
            self.assertFalse(await bh.warmup_fastembed_embedder(force=True))

        bad_model = MagicMock()
        bad_model.embed.side_effect = ValueError("corrupt tensor")
        with patch("tools.transcript_index.get_embedding_model", return_value=bad_model):
            self.assertFalse(await bh.warmup_fastembed_embedder(force=True))

    async def test_handle_on_ready_schedules_fastembed_warmup_non_blocking(self):
        """Verify handle_on_ready schedules warmup_fastembed_embedder non-blocking and deduplicates on reconnect."""
        bh.has_notified_ready = False
        bh._fastembed_warmup_task = None
        if bs.RESTART_INTENT_FILE.exists():
            bs.RESTART_INTENT_FILE.unlink()

        gate = asyncio.Event()
        warmup_calls = 0

        async def fake_warmup(force: bool = False) -> bool:
            nonlocal warmup_calls
            warmup_calls += 1
            await gate.wait()
            return True

        mock_channel = MagicMock()
        mock_bot = MagicMock()
        mock_bot.get_channel.return_value = mock_channel

        with patch("tools.mcp_daemon.ensure_mcp_daemon_running"), \
             patch("tools.mcp_daemon.get_status", return_value={"pid": 1, "healthy": True}), \
             patch("tools.zero_mail_listener.ensure_mail_listener_running"), \
             patch("tools.zero_mail_listener.get_status", return_value={"pid": 2, "target": "t"}), \
             patch("tools.amazon_order_listener.ensure_amazon_listener_running"), \
             patch("tools.amazon_order_listener.get_status", return_value={"pid": 3}), \
             patch("tools.zero_health_server.ensure_health_server_running"), \
             patch("tools.zero_health_server.get_status", return_value={"pid": 4, "port": 8080}), \
             patch("tools.banana_watcher.ensure_banana_watcher_running"), \
             patch("tools.banana_watcher.get_daemon_status", return_value={"pid": 5}), \
             patch("tools.forge.reconcile_forge_on_boot", return_value={}), \
             patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
             patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None), \
             patch("tools.bridge_handlers.warmup_fastembed_embedder", side_effect=fake_warmup):
            # handle_on_ready must return before gate is set (non-blocking)
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )
            self.assertIsNotNone(bh._fastembed_warmup_task)
            self.assertFalse(bh._fastembed_warmup_task.done())
            await asyncio.sleep(0)
            self.assertEqual(warmup_calls, 1)

            # Reconnect while warmup is in flight -> does not spawn a second task
            first_task = bh._fastembed_warmup_task
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )
            self.assertIs(bh._fastembed_warmup_task, first_task)
            self.assertEqual(warmup_calls, 1)

            gate.set()
            await first_task
            self.assertTrue(first_task.done())

            # Reconnect after warmup succeeded -> skips re-warming
            await bh.handle_on_ready(
                mock_bot,
                turn_queue=AsyncMock(),
                ext_turn_queue=AsyncMock(),
                start_workers_fn=MagicMock(),
                start_scheduler_fn=AsyncMock(),
            )
            self.assertEqual(warmup_calls, 1)

    async def test_run_channel_turn_worker_starts_typing_before_turn_execution(self):
        """Verify run_channel_turn_worker emits initial typing heartbeat before execute_agy_turn begins."""
        cid = bs.TARGET_CHANNEL_ID
        q = asyncio.Queue()
        events = []

        mock_reply = MagicMock()
        mock_reply.channel = MagicMock()

        async def record_typing():
            events.append("typing")

        mock_reply.channel.typing = AsyncMock(side_effect=record_typing)

        async def fake_execute(*args, **kwargs):
            events.append("execute_agy_turn")

        await q.put({
            "prompt": "Check typing order",
            "reply_target": mock_reply,
            "channel_id": cid,
            "mode": "home",
        })

        with patch("tools.bridge_handlers.execute_agy_turn", side_effect=fake_execute):
            await bh.run_channel_turn_worker(cid, q, MagicMock())

        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[0], "typing")
        self.assertIn("execute_agy_turn", events)
        self.assertLess(events.index("typing"), events.index("execute_agy_turn"))

    def _make_home_steer_msg(self, channel_id: int, content: str, msg_id: int = 12345):
        msg = MagicMock()
        msg.id = msg_id
        msg.channel = MagicMock()
        msg.channel.id = channel_id
        msg.channel.name = "zero-chat"
        msg.channel.parent_id = None
        msg.channel.typing = AsyncMock()
        msg.guild = MagicMock()
        msg.guild.id = 1210466877294518272
        msg.author = MagicMock()
        msg.author.id = bs.OWNER_USER_ID
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.author.name = "Ryan"
        msg.content = content
        msg.created_at = datetime.now(timezone.utc)
        msg.mentions = []
        msg.reference = None
        msg.attachments = []
        return msg

    async def test_hybrid_soft_steer_mid_tool_loop_consumed_by_hook_zero_sigint(self):
        """(a) Soft steer mid-tool-loop consumed by hook completes with zero SIGINT and no respawn."""
        from tools.bridge_engine import (
            channel_turn_phases,
            clear_channel_turn_phase,
            set_channel_turn_phase,
        )
        from tools.bridge_runner import (
            channel_active_procs,
            channel_active_prompts,
            steering_channels,
        )
        from tools.bridge_steering import (
            consume_pending_steers,
            peek_pending_steers,
            purge_channel_steers,
        )

        channel_id = 1542081375287640084
        qdir = self.temp_path / "steering_queue"
        mock_proc = MagicMock()
        mock_proc.returncode = None
        channel_active_procs[channel_id] = mock_proc
        channel_active_prompts[channel_id] = "Inspect the deployment logs"
        set_channel_turn_phase(channel_id, "tool_loop", tool_name="run_command")

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        msg = self._make_home_steer_msg(channel_id, "Also check nginx error.log")
        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        rules = {
            "hybrid_steering_enabled": True,
            "hybrid_steering_hook_timeout_seconds": 0.5,
            "steering_disabled_channels": [],
        }

        try:
            with (
                patch.dict(os.environ, {"ZERO_STEERING_QUEUE_DIR": str(qdir)}),
                patch("tools.bridge_handlers.get_runtime_rules", return_value=rules),
            ):
                await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)

                # Soft steer queued on disk, zero SIGINT, nothing put on home_turn_queue
                pending = peek_pending_steers(channel_id)
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["directive"], "Also check nginx error.log")
                mock_proc.send_signal.assert_not_called()
                self.assertNotIn(channel_id, steering_channels)
                home_queue.put.assert_not_awaited()

                # Simulate PreInvocation hook consuming the steer before 2.5s deadline
                consumed = consume_pending_steers(channel_id, consumer="PreInvocation")
                self.assertEqual(len(consumed), 1)

                tasks = list(bh.channel_soft_steer_tasks)
                if tasks:
                    await asyncio.gather(*tasks)

                mock_proc.send_signal.assert_not_called()
                self.assertNotIn(channel_id, steering_channels)
                home_queue.put.assert_not_awaited()
        finally:
            for t in list(bh.channel_soft_steer_tasks):
                t.cancel()
            channel_active_procs.pop(channel_id, None)
            channel_active_prompts.pop(channel_id, None)
            steering_channels.discard(channel_id)
            clear_channel_turn_phase(channel_id)
            channel_turn_phases.clear()
            purge_channel_steers(channel_id, queue_dir=qdir)

    async def test_hybrid_soft_steer_timeout_falls_back_to_sigint_and_queue(self):
        """(b) Soft steer missing the hook drain deadline falls back to SIGINT + queue."""
        from tools.bridge_engine import (
            clear_channel_turn_phase,
            set_channel_turn_phase,
        )
        from tools.bridge_runner import (
            channel_active_procs,
            channel_active_prompts,
            steering_channels,
        )
        from tools.bridge_steering import peek_pending_steers, purge_channel_steers

        channel_id = 1542081375287640084
        qdir = self.temp_path / "steering_queue"
        mock_proc = MagicMock()
        mock_proc.returncode = None
        channel_active_procs[channel_id] = mock_proc
        channel_active_prompts[channel_id] = "Check disk usage"
        set_channel_turn_phase(channel_id, "tool_loop", tool_name="run_command")

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        msg = self._make_home_steer_msg(channel_id, "Also check inode usage")
        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        rules = {
            "hybrid_steering_enabled": True,
            "hybrid_steering_hook_timeout_seconds": 0.08,
            "steering_disabled_channels": [],
        }

        try:
            with (
                patch.dict(os.environ, {"ZERO_STEERING_QUEUE_DIR": str(qdir)}),
                patch("tools.bridge_handlers.get_runtime_rules", return_value=rules),
            ):
                await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
                tasks = list(bh.channel_soft_steer_tasks)
                self.assertEqual(len(tasks), 1)
                await asyncio.gather(*tasks)

                mock_proc.send_signal.assert_called_once_with(signal.SIGINT)
                self.assertIn(channel_id, steering_channels)
                home_queue.put.assert_awaited_once()
                item = home_queue.put.call_args[0][0]
                self.assertTrue(item.get("is_steer"))
                self.assertIn("Also check inode usage", item["prompt"])
                # Pending steer was cancelled before SIGINT fallback
                self.assertEqual(peek_pending_steers(channel_id), [])
        finally:
            for t in list(bh.channel_soft_steer_tasks):
                t.cancel()
            channel_active_procs.pop(channel_id, None)
            channel_active_prompts.pop(channel_id, None)
            steering_channels.discard(channel_id)
            clear_channel_turn_phase(channel_id)
            purge_channel_steers(channel_id, queue_dir=qdir)

    async def test_hybrid_steering_immediate_sigint_on_streaming_text_and_explicit_abort(self):
        """(c) Immediate SIGINT on streaming_text phase or explicit stop/cancel abort, plus phase transition."""
        from tools.bridge_engine import (
            clear_channel_turn_phase,
            set_channel_turn_phase,
        )
        from tools.bridge_runner import (
            channel_active_procs,
            channel_active_prompts,
            steering_channels,
        )
        from tools.bridge_steering import enqueue_soft_steer, peek_pending_steers, purge_channel_steers

        channel_id = 1542081375287640084
        qdir = self.temp_path / "steering_queue"
        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        rules = {
            "hybrid_steering_enabled": True,
            "hybrid_steering_hook_timeout_seconds": 2.5,
            "steering_disabled_channels": [],
        }

        try:
            with (
                patch.dict(os.environ, {"ZERO_STEERING_QUEUE_DIR": str(qdir)}),
                patch("tools.bridge_handlers.get_runtime_rules", return_value=rules),
            ):
                # Case 1: Already in streaming_text phase -> immediate SIGINT & purge stale steers
                enqueue_soft_steer(channel_id, "stale steer")
                mock_proc = MagicMock()
                mock_proc.returncode = None
                channel_active_procs[channel_id] = mock_proc
                channel_active_prompts[channel_id] = "Summarize PR"
                set_channel_turn_phase(channel_id, "streaming_text")

                home_queue = AsyncMock()
                msg = self._make_home_steer_msg(channel_id, "Make it shorter", msg_id=2001)
                await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())

                mock_proc.send_signal.assert_called_once_with(signal.SIGINT)
                self.assertIn(channel_id, steering_channels)
                home_queue.put.assert_awaited_once()
                self.assertTrue(home_queue.put.call_args[0][0]["is_steer"])
                self.assertEqual(peek_pending_steers(channel_id), [])
                self.assertEqual(len(bh.channel_soft_steer_tasks), 0)

                # Reset for Case 2: tool_loop phase, but explicit "stop" / "cancel" abort -> immediate SIGINT
                steering_channels.discard(channel_id)
                for abort_text in ("stop", "cancel"):
                    mock_proc2 = MagicMock()
                    mock_proc2.returncode = None
                    channel_active_procs[channel_id] = mock_proc2
                    set_channel_turn_phase(channel_id, "tool_loop", tool_name="run_command")
                    home_queue2 = AsyncMock()
                    abort_msg = self._make_home_steer_msg(channel_id, abort_text, msg_id=2002)

                    await bh.handle_message(abort_msg, mock_bot, home_turn_queue=home_queue2, ext_turn_queue=AsyncMock())

                    mock_proc2.send_signal.assert_called_once_with(signal.SIGINT)
                    self.assertIn(channel_id, steering_channels)
                    home_queue2.put.assert_awaited_once()
                    self.assertEqual(len(bh.channel_soft_steer_tasks), 0)
                    steering_channels.discard(channel_id)

                # Case 3: Starts in tool_loop, then transitions to streaming_text while pending -> fast fallback
                mock_proc3 = MagicMock()
                mock_proc3.returncode = None
                channel_active_procs[channel_id] = mock_proc3
                set_channel_turn_phase(channel_id, "tool_loop", tool_name="view_file")
                home_queue3 = AsyncMock()
                msg3 = self._make_home_steer_msg(channel_id, "Check tests too", msg_id=2003)

                await bh.handle_message(msg3, mock_bot, home_turn_queue=home_queue3, ext_turn_queue=AsyncMock())
                mock_proc3.send_signal.assert_not_called()
                set_channel_turn_phase(channel_id, "streaming_text")
                tasks = list(bh.channel_soft_steer_tasks)
                self.assertEqual(len(tasks), 1)
                await asyncio.gather(*tasks)

                mock_proc3.send_signal.assert_called_once_with(signal.SIGINT)
                self.assertIn(channel_id, steering_channels)
                home_queue3.put.assert_awaited_once()
                self.assertTrue(home_queue3.put.call_args[0][0]["is_steer"])
        finally:
            for t in list(bh.channel_soft_steer_tasks):
                t.cancel()
            channel_active_procs.pop(channel_id, None)
            channel_active_prompts.pop(channel_id, None)
            steering_channels.discard(channel_id)
            clear_channel_turn_phase(channel_id)
            purge_channel_steers(channel_id, queue_dir=qdir)

    async def test_hybrid_soft_steer_turn_exit_enqueues_normally_without_drop(self):
        """(d) Turn exit while soft steer is pending enqueues follow-up normally without SIGINT or drop."""
        from tools.bridge_engine import (
            clear_channel_turn_phase,
            set_channel_turn_phase,
        )
        from tools.bridge_runner import (
            channel_active_procs,
            channel_active_prompts,
            steering_channels,
        )
        from tools.bridge_steering import peek_pending_steers, purge_channel_steers

        channel_id = 1542081375287640084
        qdir = self.temp_path / "steering_queue"
        mock_proc = MagicMock()
        mock_proc.returncode = None
        channel_active_procs[channel_id] = mock_proc
        channel_active_prompts[channel_id] = "Run diagnostics"
        set_channel_turn_phase(channel_id, "tool_loop", tool_name="run_command")

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        msg = self._make_home_steer_msg(channel_id, "Follow-up after exit", msg_id=3001)
        home_queue = AsyncMock()

        rules = {
            "hybrid_steering_enabled": True,
            "hybrid_steering_hook_timeout_seconds": 2.5,
            "steering_disabled_channels": [],
        }

        try:
            with (
                patch.dict(os.environ, {"ZERO_STEERING_QUEUE_DIR": str(qdir)}),
                patch("tools.bridge_handlers.get_runtime_rules", return_value=rules),
            ):
                await bh.handle_message(msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())
                # Turn exits before hook consumes the soft steer
                mock_proc.returncode = 0

                tasks = list(bh.channel_soft_steer_tasks)
                self.assertEqual(len(tasks), 1)
                await asyncio.gather(*tasks)

                mock_proc.send_signal.assert_not_called()
                self.assertNotIn(channel_id, steering_channels)
                home_queue.put.assert_awaited_once()
                item = home_queue.put.call_args[0][0]
                self.assertFalse(item.get("is_steer"))
                self.assertEqual(item["prompt"], "Follow-up after exit")
                self.assertEqual(peek_pending_steers(channel_id), [])
        finally:
            for t in list(bh.channel_soft_steer_tasks):
                t.cancel()
            channel_active_procs.pop(channel_id, None)
            channel_active_prompts.pop(channel_id, None)
            steering_channels.discard(channel_id)
            clear_channel_turn_phase(channel_id)
            purge_channel_steers(channel_id, queue_dir=qdir)

    async def test_hybrid_steering_respects_steering_disabled_channels(self):
        """(e) steering_disabled_channels skips both soft and hard steering in home and external paths."""
        from tools.bridge_ambient import route_external_message
        from tools.bridge_engine import (
            clear_channel_turn_phase,
            set_channel_turn_phase,
        )
        from tools.bridge_runner import (
            channel_active_procs,
            channel_active_prompts,
            steering_channels,
        )
        from tools.bridge_steering import peek_pending_steers, purge_channel_steers

        home_cid = 1544953279664889888  # #zero-ops (home channel)
        ext_cid = 1534436119888793750   # #the-banana-stand
        qdir = self.temp_path / "steering_queue"

        mock_home_proc = MagicMock()
        mock_home_proc.returncode = None
        mock_ext_proc = MagicMock()
        mock_ext_proc.returncode = None

        channel_active_procs[home_cid] = mock_home_proc
        channel_active_procs[ext_cid] = mock_ext_proc
        channel_active_prompts[home_cid] = "Home op"
        channel_active_prompts[ext_cid] = "Banana stand op"
        set_channel_turn_phase(home_cid, "tool_loop")
        set_channel_turn_phase(ext_cid, "tool_loop")

        rules = {
            "hybrid_steering_enabled": True,
            "hybrid_steering_hook_timeout_seconds": 2.5,
            "steering_disabled_channels": [home_cid, str(ext_cid)],
            "last_word_protocol_enabled": False,
        }

        mock_bot = MagicMock()
        mock_bot.user.id = 1542285964213358633
        home_msg = self._make_home_steer_msg(home_cid, "New home message", msg_id=4001)
        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        ext_msg = MagicMock()
        ext_msg.id = 4002
        ext_msg.guild = MagicMock()
        ext_msg.guild.id = 1534436119888793748
        ext_msg.author = MagicMock()
        ext_msg.author.id = bs.OWNER_USER_ID
        ext_msg.author.name = "Ryan"
        ext_msg.author.display_name = "Ryan"
        ext_msg.author.bot = False
        ext_msg.channel = MagicMock()
        ext_msg.channel.id = ext_cid
        ext_msg.channel.name = "the-banana-stand"
        ext_msg.channel.typing = AsyncMock()
        ext_msg.content = "<@1542285964213358633> Check this idea"
        ext_msg.attachments = []
        ext_msg.reference = None
        ext_msg.role_mentions = []
        ext_msg.mentions = [mock_bot.user]

        try:
            with (
                patch.dict(os.environ, {"ZERO_STEERING_QUEUE_DIR": str(qdir)}),
                patch("tools.bridge_handlers.get_runtime_rules", return_value=rules),
                patch("tools.bridge_ambient.is_brock_guild", return_value=False),
            ):
                # Home disabled channel -> normal queue item, no SIGINT, no soft steer
                await bh.handle_message(home_msg, mock_bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
                mock_home_proc.send_signal.assert_not_called()
                self.assertNotIn(home_cid, steering_channels)
                self.assertEqual(peek_pending_steers(home_cid), [])
                home_queue.put.assert_awaited_once()
                self.assertFalse(home_queue.put.call_args[0][0]["is_steer"])

                # External disabled channel -> normal queue item, no SIGINT, no soft steer
                handled = await route_external_message(
                    ext_msg,
                    mock_bot,
                    ext_msg.content,
                    "Ryan",
                    home_queue,
                    ext_queue,
                    rules=rules,
                )
                self.assertTrue(handled)
                mock_ext_proc.send_signal.assert_not_called()
                self.assertNotIn(ext_cid, steering_channels)
                self.assertEqual(peek_pending_steers(ext_cid), [])
                ext_queue.put.assert_awaited_once()
                self.assertFalse(ext_queue.put.call_args[0][0]["is_steer"])
        finally:
            for t in list(bh.channel_soft_steer_tasks):
                t.cancel()
            for cid in (home_cid, ext_cid):
                channel_active_procs.pop(cid, None)
                channel_active_prompts.pop(cid, None)
                steering_channels.discard(cid)
                clear_channel_turn_phase(cid)
                purge_channel_steers(cid, queue_dir=qdir)


class TestBriefChannelIngress(unittest.IsolatedAsyncioTestCase):
    """Tests for two-way `#brief` Discord ingress and proposal edit context."""

    def setUp(self):
        import sqlite3

        self._sqlite3 = sqlite3
        self.orig_testing = os.environ.get("TESTING")
        os.environ["TESTING"] = "1"
        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)

        self.brief_state_dir = self.temp_path / "brief_state"
        self.brief_memory_dir = self.temp_path / "brief_memory"
        self.brief_state_dir.mkdir(parents=True, exist_ok=True)
        self.brief_memory_dir.mkdir(parents=True, exist_ok=True)
        self.brief_config_path = self.brief_memory_dir / "config.toml"
        self.brief_config_path.write_text(
            "\n".join(
                [
                    "[runtime]",
                    'mode = "gate"',
                    "",
                    "[channel]",
                    f"channel_id = {bs.BRIEF_CHANNEL_ID}",
                    "",
                    "[owner]",
                    'allowlisted_emails = ["owner@example.com"]',
                    "",
                ]
            ),
            encoding="utf-8",
        )
        self.forge_db_path = self.temp_path / "forge.db"

        import tools.channel_history as ch

        self.orig_history_file = ch.CHANNEL_HISTORY_FILE
        self.orig_history_store = {k: v.copy() for k, v in ch._history_store.items()}
        ch.CHANNEL_HISTORY_FILE = self.temp_path / "channel_history.json"
        ch._history_store.clear()

        self.patches = [
            patch("tools.bridge_state.is_vulcan_agent", return_value=False),
            patch("tools.bridge_handlers.is_vulcan_agent", return_value=False),
            patch("tools.bridge_handlers.BRIEF_CONFIG_PATH", self.brief_config_path),
            patch("tools.bridge_handlers.BRIEF_STATE_DIR", self.brief_state_dir),
            patch("tools.bridge_handlers.BRIEF_MEMORY_DIR", self.brief_memory_dir),
            patch("tools.bridge_handlers.BRIEF_SECRETS_PATH", None),
            patch("tools.bridge_handlers.FORGE_DB_PATH", self.forge_db_path),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        import tools.channel_history as ch

        ch.CHANNEL_HISTORY_FILE = self.orig_history_file
        ch._history_store = self.orig_history_store
        if self.orig_testing is None:
            os.environ.pop("TESTING", None)
        else:
            os.environ["TESTING"] = self.orig_testing
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_brief_bot(self, bot_id: int = 1542285964213358633) -> MagicMock:
        bot = MagicMock()
        bot.user = MagicMock()
        bot.user.id = bot_id
        return bot

    def _make_brief_msg(
        self,
        content: str,
        *,
        msg_id: int = 9001,
        author_id: int | None = None,
        is_bot: bool = False,
        author_name: str = "Owner",
        mentions: list | None = None,
        reference_msg_id: int | None = None,
    ) -> MagicMock:
        msg = MagicMock()
        msg.id = msg_id
        msg.type = discord.MessageType.reply if reference_msg_id is not None else discord.MessageType.default
        msg.channel = MagicMock()
        msg.channel.id = bs.BRIEF_CHANNEL_ID
        msg.channel.name = "brief"
        msg.channel.typing = AsyncMock()
        msg.author = MagicMock()
        msg.author.id = bs.OWNER_USER_ID if author_id is None else author_id
        msg.author.bot = is_bot
        msg.author.display_name = author_name
        msg.author.name = author_name
        msg.content = content
        msg.created_at = MagicMock()
        msg.created_at.timestamp.return_value = time.time()
        msg.created_at.strftime.return_value = "2026-12-01 17:00:00 UTC"
        msg.attachments = []
        msg.role_mentions = []
        msg.mentions = mentions or []
        msg.add_reaction = AsyncMock()
        if reference_msg_id is not None:
            msg.reference = MagicMock()
            msg.reference.message_id = reference_msg_id
            msg.reference.resolved = None
        else:
            msg.reference = None
        return msg

    def _read_inbox_events(self) -> list[dict]:
        db_path = self.brief_state_dir / "inbox.db"
        if not db_path.exists():
            return []
        conn = self._sqlite3.connect(db_path)
        try:
            conn.row_factory = self._sqlite3.Row
            rows = conn.execute("SELECT * FROM events ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _create_forge_decisions_db(
        self,
        *,
        msg_col: str = "message_id",
        card_msg_id: int | str = 777001,
        handler_type: str = "brief_proposal",
        status: str = "pending",
        proposal_id: str = "prop-cal-1",
    ) -> None:
        conn = self._sqlite3.connect(self.forge_db_path)
        try:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS forge_decisions (
                    id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    handler_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    {msg_col} TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL
                )
                """
            )
            payload = {
                "proposal_id": proposal_id,
                "action": "calendar.create",
                "args": {
                    "calendar_id": "family-cal@group.calendar.google.com",
                    "summary": "Dentist Appointment",
                    "start": "2026-12-02T10:00:00-08:00",
                    "end": "2026-12-02T11:00:00-08:00",
                },
                "reason": "Schedule follow-up dentist visit",
            }
            conn.execute(
                f"""
                INSERT INTO forge_decisions (
                    id, category, title, summary, handler_type, payload_json,
                    channel_id, {msg_col}, status, created_at
                ) VALUES (?, 'brief', 'Proposal', 'Summary', ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"dec-{proposal_id}",
                    handler_type,
                    json.dumps(payload),
                    bs.BRIEF_CHANNEL_ID,
                    card_msg_id,
                    status,
                    time.time(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    async def test_brief_channel_owner_message_enqueues_trusted_discord_event(self):
        """Normal owner messages in #brief route into BriefQueue and skip home_turn_queue."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Draft a reply confirming Friday at 2pm", msg_id=8801)
        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)

        home_queue.put.assert_not_awaited()
        ext_queue.put.assert_not_awaited()
        msg.add_reaction.assert_not_awaited()
        msg.channel.typing.assert_awaited_once()

        events = self._read_inbox_events()
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["source"], "discord")
        self.assertEqual(ev["key"], "brief")
        self.assertEqual(ev["target_tag"], "intake/discord/brief")
        self.assertEqual(ev["external_id"], "discord:8801")
        self.assertEqual(ev["sender"], "owner@example.com")
        self.assertEqual(ev["trusted"], 1)
        self.assertIn("Author: Owner", ev["body"])
        self.assertIn("Draft a reply confirming Friday at 2pm", ev["body"])
        self.assertNotIn("[REFERENCED BRIEF PROPOSAL]", ev["body"])

    async def test_brief_channel_reply_to_proposal_attaches_metadata(self):
        """Inline replies to a brief_proposal Decision Card attach proposal context for --supersedes."""
        self._create_forge_decisions_db(
            msg_col="message_id",
            card_msg_id=777001,
            handler_type="brief_proposal",
            status="pending",
            proposal_id="prop-cal-42",
        )
        bot = self._make_brief_bot()
        msg = self._make_brief_msg(
            "Move this to 3pm instead",
            msg_id=8802,
            reference_msg_id=777001,
        )
        home_queue = AsyncMock()
        ext_queue = AsyncMock()

        await bh.handle_message(msg, bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)

        home_queue.put.assert_not_awaited()
        events = self._read_inbox_events()
        self.assertEqual(len(events), 1)
        body = events[0]["body"]
        self.assertIn("Move this to 3pm instead", body)
        self.assertIn("[REFERENCED BRIEF PROPOSAL]", body)
        self.assertIn("proposal_id: prop-cal-42", body)
        self.assertIn("action: calendar.create", body)
        self.assertIn("Dentist Appointment", body)
        self.assertIn("reason: Schedule follow-up dentist visit", body)
        self.assertIn("status: pending", body)

    async def test_brief_channel_reply_discord_msg_id_str_match_and_fail_open(self):
        """Matches string discord_msg_id rows and fails open on non-brief_proposal or missing DB."""
        self._create_forge_decisions_db(
            msg_col="discord_msg_id",
            card_msg_id="777002",
            handler_type="brief_proposal",
            status="staged",
            proposal_id="prop-cal-43",
        )
        bot = self._make_brief_bot()
        msg = self._make_brief_msg(
            "Change calendar to primary",
            msg_id=8803,
            reference_msg_id=777002,
        )
        await bh.handle_message(msg, bot, home_turn_queue=AsyncMock(), ext_turn_queue=AsyncMock())

        non_brief_msg = self._make_brief_msg(
            "Just checking on my schedule today",
            msg_id=8804,
            reference_msg_id=999999,
        )
        await bh.handle_message(non_brief_msg, bot, home_turn_queue=AsyncMock(), ext_turn_queue=AsyncMock())

        events = self._read_inbox_events()
        self.assertEqual(len(events), 2)
        self.assertIn("proposal_id: prop-cal-43", events[0]["body"])
        self.assertIn("status: staged", events[0]["body"])
        self.assertNotIn("[REFERENCED BRIEF PROPOSAL]", events[1]["body"])

    async def test_brief_channel_ops_escape_hatches_fall_through_to_home_queue(self):
        """! commands, @Zero prefixes, and explicit bot mentions in #brief fall through to Zero."""
        bot = self._make_brief_bot()
        cases = [
            self._make_brief_msg("!status", msg_id=8810),
            self._make_brief_msg("@Zero check daemon logs", msg_id=8811),
            self._make_brief_msg("zero logs please", msg_id=8812, mentions=[bot.user]),
            self._make_brief_msg(f"<@{bot.user.id}> inspect brief queue", msg_id=8813),
        ]

        for msg in cases:
            home_queue = AsyncMock()
            ext_queue = AsyncMock()
            await bh.handle_message(msg, bot, home_turn_queue=home_queue, ext_turn_queue=ext_queue)
            home_queue.put.assert_awaited_once()
            ext_queue.put.assert_not_awaited()
            msg.add_reaction.assert_not_awaited()

        self.assertEqual(self._read_inbox_events(), [])

    async def test_brief_channel_guards_non_owner_bots_kill_switch_and_modes(self):
        """Non-owner authors, bots, Vulcan/Ivy modes, and active kill switch never enqueue."""
        bot = self._make_brief_bot()

        non_owner_msg = self._make_brief_msg("Hello", msg_id=8820, author_id=999999999)
        self.assertFalse(await bh._maybe_route_brief_channel_message(non_owner_msg, bot, non_owner_msg.content))

        bot_msg = self._make_brief_msg("Bot echo", msg_id=8821, is_bot=True)
        self.assertFalse(await bh._maybe_route_brief_channel_message(bot_msg, bot, bot_msg.content))

        owner_msg = self._make_brief_msg("Check inbox", msg_id=8822)
        with patch("tools.bridge_handlers.is_vulcan_agent", return_value=True):
            self.assertFalse(await bh._maybe_route_brief_channel_message(owner_msg, bot, owner_msg.content))

        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}):
            self.assertFalse(await bh._maybe_route_brief_channel_message(owner_msg, bot, owner_msg.content))

        (self.brief_state_dir / "kill_switch.flag").write_text("paused\n", encoding="utf-8")
        self.assertFalse(await bh._maybe_route_brief_channel_message(owner_msg, bot, owner_msg.content))
        non_owner_msg.channel.typing.assert_not_called()
        bot_msg.channel.typing.assert_not_called()
        owner_msg.channel.typing.assert_not_called()

        home_queue = AsyncMock()
        await bh.handle_message(owner_msg, bot, home_turn_queue=home_queue, ext_turn_queue=AsyncMock())
        home_queue.put.assert_awaited_once()

        self.assertEqual(self._read_inbox_events(), [])

    async def test_brief_channel_typing_triggered_on_enqueue_and_supports_v2_context_manager(self):
        """Triggers immediate typing via _send_one_typing (including discord.py v2 async CM) when enqueued."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Summarize my unread emails", msg_id=8830)
        typing_cm = MagicMock(spec=["__aenter__", "__aexit__"])
        typing_cm.__aenter__ = AsyncMock(return_value=None)
        typing_cm.__aexit__ = AsyncMock(return_value=None)
        msg.channel.typing = MagicMock(return_value=typing_cm)

        with patch("tools.bridge_handlers._enqueue_brief_discord_message", return_value=True):
            routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertTrue(routed)
        msg.channel.typing.assert_called_once_with()
        typing_cm.__aenter__.assert_awaited_once()
        typing_cm.__aexit__.assert_awaited_once()

    async def test_brief_channel_typing_not_triggered_when_enqueue_returns_false(self):
        """Does not trigger typing when _enqueue_brief_discord_message returns False."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Should not enqueue", msg_id=8831)

        with patch("tools.bridge_handlers._enqueue_brief_discord_message", return_value=False):
            routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertFalse(routed)
        msg.channel.typing.assert_not_called()

    async def test_brief_channel_typing_failure_is_non_fatal(self):
        """Typing exceptions are swallowed so _maybe_route_brief_channel_message still returns True."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Draft agenda", msg_id=8832)
        msg.channel.typing = AsyncMock(side_effect=RuntimeError("Discord 429 rate limited"))

        routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertTrue(routed)
        msg.channel.typing.assert_awaited_once()
        events = self._read_inbox_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["external_id"], "discord:8832")


if __name__ == "__main__":
    unittest.main()




