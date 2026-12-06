"""Unit tests for bridge pipeline prompt formatting, human name clarity, and reply gating."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path = [p for p in sys.path if p != "/workspace"]
sys.path.insert(0, str(REPO_ROOT))

# Purge any previously imported tools modules from sys.modules
for mod_name in list(sys.modules.keys()):
    if mod_name == "tools" or mod_name.startswith("tools."):
        del sys.modules[mod_name]

from tools.bridge_ambient import route_external_message
from tools.bridge_formatting import format_for_discord
from tools.bridge_pipeline import prepare_turn_prompt


class TestBridgePromptAndFormatting(unittest.IsolatedAsyncioTestCase):

    def test_resumed_external_prompt_plain_names_guidance(self):
        """Verify resumed external turn prompt instructs using plain human names and peer bot snowflakes."""
        with patch("tools.bridge_state.get_channel_session_id", return_value="conv-test-1"), \
             patch("tools.bridge_state.get_reset_session_keys", return_value=set()), \
             patch("tools.bridge_stream.get_latest_transcript_step_index", return_value=2), \
             patch("tools.channel_history.format_channel_context", return_value=""):
            prompt = prepare_turn_prompt(
                prompt="Checking in on task status",
                mode="external",
                channel_id=1534452820995080192,
                sess_key="1534452820995080192",
                author_name="Ryan",
            )
            self.assertIn("CRAB CAVERN MULTI-AGENT COLLABORATION ENVIRONMENT — RESUMED TURN", prompt)
            self.assertIn("plain names (Mike, Dr. Coley, Alex, Ryan)", prompt)
            self.assertIn("reserve physical Discord snowflakes (<@ID>) strictly for waking peer bots (Amos, Marvin, Aerial)", prompt)

    def test_crab_cavern_prompt_file_rule_19(self):
        """Verify config/prompts/crab_cavern_prompt.md contains clarified Rule 19."""
        prompt_path = REPO_ROOT / "config" / "prompts" / "crab_cavern_prompt.md"
        if not prompt_path.exists():
            prompt_path = Path("/workspace/config/prompts/crab_cavern_prompt.md")
        self.assertTrue(prompt_path.exists())
        content = prompt_path.read_text()
        self.assertIn("19. PHYSICAL SNOWFLAKE ADDRESSING DISCIPLINE", content)
        self.assertIn("plain names (Mike, Dr. Coley, Alex, Ryan)", content)
        self.assertIn("waking peer bots (Amos, Marvin, Aerial)", content)

    def test_midsentence_snowflake_unwrapping(self):
        """Verify mid-sentence backticked mentions are unwrapped to live snowflakes."""
        text = "Hey `<@1468012353206354197>` what do you think about `<#1534436119888793750>`?"
        cleaned = format_for_discord(text)
        self.assertIn("<@1468012353206354197>", cleaned)
        self.assertNotIn("`<@1468012353206354197>`", cleaned)
        self.assertIn("<#1534436119888793750>", cleaned)
        self.assertNotIn("`<#1534436119888793750>`", cleaned)

    def test_strip_trailing_streaming_cursor_glyphs(self):
        """Verify trailing Unicode block-cursor glyphs (▋ U+258B, █ U+2588, etc.) are stripped while preserving code spans."""
        # 1. Trailing cursor at the end of a message
        self.assertEqual(
            format_for_discord("Deployment completed cleanly. ▋"),
            "Deployment completed cleanly.",
        )
        self.assertEqual(
            format_for_discord("All checks passed!▋\n"),
            "All checks passed!",
        )
        # 2. Trailing cursor immediately before [CHOICES: ...]
        self.assertEqual(
            format_for_discord("Ready to deploy. ▋\n\n[CHOICES: Deploy | Cancel]"),
            "Ready to deploy.\n\n[CHOICES: Deploy | Cancel]",
        )
        # 3. Intentional block glyphs inside inline code and fenced code blocks are preserved
        code_msg = "Progress bar: `[████████▋  ] 85%` and inline `▋`:\n```\n████▋\n```▋"
        formatted_code = format_for_discord(code_msg)
        self.assertIn("`[████████▋  ] 85%`", formatted_code)
        self.assertIn("`▋`", formatted_code)
        self.assertIn("```\n████▋\n```", formatted_code)
        self.assertFalse(formatted_code.endswith("▋"))

    async def test_route_external_message_reply_to_other_ignored(self):
        """Verify inline replies to other users return True immediately without chiming in."""
        msg = MagicMock()
        msg.author.bot = False
        msg.author.id = 179407724335988736
        msg.channel.id = 1534452820995080192
        msg.reference = MagicMock()
        msg.reference.message_id = 999111
        msg.reference.resolved = None
        msg.mentions = []
        msg.role_mentions = []

        bot = MagicMock()
        bot.user.id = 1542285964213358633

        home_q = asyncio.Queue()
        ext_q = asyncio.Queue()

        with patch("tools.bridge_ambient.resolve_is_reply_to_zero", return_value=False):
            handled = await route_external_message(
                msg=msg,
                bot=bot,
                content="Sounds good, let's proceed.",
                author_name="Ryan",
                home_turn_queue=home_q,
                ext_turn_queue=ext_q,
                rules={"ambient_classifier_enabled": True},
            )
            self.assertTrue(handled)
            self.assertTrue(ext_q.empty())


class TestBridgeSlashAndButtonAuth(unittest.IsolatedAsyncioTestCase):

    def _make_interaction(self, user_id: int, channel_id: int, custom_id: str = ""):
        import discord
        interaction = MagicMock()
        interaction.id = 42424242
        interaction.type = discord.InteractionType.component
        interaction.user = MagicMock()
        interaction.user.id = user_id
        interaction.user.name = "Tester"
        interaction.user.display_name = "Tester"
        interaction.channel_id = channel_id
        interaction.channel = MagicMock()
        interaction.channel.id = channel_id
        interaction.channel.category_id = None
        interaction.channel.parent_id = None
        interaction.channel.parent = None
        interaction.channel.send = AsyncMock()
        interaction.data = {"custom_id": custom_id}
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.response.send_modal = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        interaction.message = MagicMock()
        interaction.message.edit = AsyncMock()
        return interaction

    async def test_all_slash_commands_reject_non_owner(self):
        """Verify every slash command in tools/bridge.py rejects non-owner callers ephemerally before defer()."""
        from tools import bridge

        non_owner_id = 999888777666
        home_ch = bridge.TARGET_CHANNEL_ID
        invocations = [
            (bridge.slash_new, ("hello",)),
            (bridge.slash_reset, ()),
            (bridge.slash_model, ("argon",)),
            (bridge.slash_quota, ("card",)),
            (bridge.slash_reload, ("in-place",)),
            (bridge.slash_crab, ("status", "", 3)),
            (bridge.slash_run, ("heartbeat",)),
            (bridge.slash_logs, ("24h",)),
            (bridge.slash_triage, ()),
            (bridge.slash_heartbeat, ()),
            (bridge.slash_tasks, ()),
            (bridge.slash_sidecars, ()),
            (bridge.slash_title, ("New Thread Title",)),
            (bridge.slash_queue, ()),
            (bridge.slash_voice, ("status", "")),
        ]
        # Verify our test covers every registered slash command on bot.tree
        registered_names = {cmd.name for cmd in bridge.bot.tree.get_commands()}
        tested_names = {cmd.name for cmd, _ in invocations}
        self.assertEqual(registered_names, tested_names)

        for cmd, args in invocations:
            interaction = self._make_interaction(user_id=non_owner_id, channel_id=home_ch)
            await cmd.callback(interaction, *args)
            interaction.response.defer.assert_not_awaited()
            interaction.response.send_message.assert_awaited_once()
            _, kwargs = interaction.response.send_message.call_args
            self.assertTrue(kwargs.get("ephemeral"), f"/{cmd.name} denial must be ephemeral")

    async def test_home_only_slash_commands_reject_non_home_channel_for_owner(self):
        """Verify Home-only slash commands (/triage, /run, /logs, /tasks, /quota, /sidecars, /heartbeat, /voice) reject non-home channels even for OWNER_USER_ID."""
        from tools import bridge

        non_home_ch = 1534452820995080192  # #lounge (Crab Cavern)
        home_only_invocations = [
            (bridge.slash_triage, ()),
            (bridge.slash_run, ("heartbeat",)),
            (bridge.slash_logs, ("24h",)),
            (bridge.slash_tasks, ()),
            (bridge.slash_quota, ("card",)),
            (bridge.slash_sidecars, ()),
            (bridge.slash_heartbeat, ()),
            (bridge.slash_voice, ("status", "")),
        ]
        for cmd, args in home_only_invocations:
            interaction = self._make_interaction(user_id=bridge.OWNER_USER_ID, channel_id=non_home_ch)
            await cmd.callback(interaction, *args)
            interaction.response.defer.assert_not_awaited()
            interaction.response.send_message.assert_awaited_once()
            msg_text = interaction.response.send_message.call_args[0][0]
            self.assertIn("Home", msg_text)
            self.assertTrue(interaction.response.send_message.call_args[1].get("ephemeral"))

    async def test_on_button_interaction_non_owner_forge_edit_no_modal_or_db_read(self):
        """Verify non-owner clicking forge_edit: gets ephemeral denial without reading payload_json or opening ForgeDecisionEditModal."""
        from tools import bridge

        interaction = self._make_interaction(
            user_id=999888777,
            channel_id=bridge.TARGET_CHANNEL_ID,
            custom_id="forge_edit:dec-1234",
        )
        with patch("tools.forge.get_db_connection") as mock_db, \
             patch("tools.forge.ForgeDecisionEditModal") as mock_modal:
            await bridge.on_button_interaction(interaction)
            mock_db.assert_not_called()
            mock_modal.assert_not_called()
            interaction.response.send_modal.assert_not_awaited()
            interaction.message.edit.assert_not_awaited()
            interaction.response.send_message.assert_awaited_once()
            self.assertTrue(interaction.response.send_message.call_args[1].get("ephemeral"))

    async def test_on_button_interaction_non_owner_forge_approve_dismiss_choice_no_mutation(self):
        """Verify non-owner clicking forge_approve:, forge_dismiss:, or choice: cannot disable buttons, edit embeds, or execute actions."""
        from tools import bridge

        for cid in ("forge_approve:dec-55", "forge_dismiss:dec-55", "choice:Restart Zero"):
            interaction = self._make_interaction(
                user_id=999888777,
                channel_id=bridge.TARGET_CHANNEL_ID,
                custom_id=cid,
            )
            with patch("tools.forge.execute_decision") as mock_exec, \
                 patch("tools.forge.dismiss_decision") as mock_dismiss, \
                 patch("tools.bridge._button_choice_callback", new_callable=AsyncMock) as mock_choice:
                await bridge.on_button_interaction(interaction)
                mock_exec.assert_not_called()
                mock_dismiss.assert_not_called()
                mock_choice.assert_not_awaited()
                interaction.response.defer.assert_not_awaited()
                interaction.message.edit.assert_not_awaited()
                interaction.response.send_message.assert_awaited_once()
                self.assertTrue(interaction.response.send_message.call_args[1].get("ephemeral"))


class TestBridgeSignalHygiene(unittest.TestCase):

    def test_no_global_sigchld_handler_registered(self):
        """Verify tools/bridge.py does not install a global SIGCHLD reaper that races subprocess exit codes."""
        import signal
        import subprocess

        from tools import bridge

        self.assertFalse(hasattr(bridge, "_handle_sigchld"))
        bridge_src = (REPO_ROOT / "tools" / "bridge.py").read_text(encoding="utf-8")
        self.assertNotIn("SIGCHLD", bridge_src)
        self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_DFL)

        # Child non-zero exit codes must be preserved without ECHILD coercion
        res = subprocess.run(
            [sys.executable, "-c", "import sys; sys.exit(42)"],
            timeout=10,
            check=False,
        )
        self.assertEqual(res.returncode, 42)


class TestRoleSidecarJobsAndSlashRun(unittest.IsolatedAsyncioTestCase):

    def _make_home_interaction(self, user_id: int, channel_id: int):
        import discord
        interaction = MagicMock()
        interaction.id = 777888999
        interaction.type = discord.InteractionType.application_command
        interaction.user = MagicMock()
        interaction.user.id = user_id
        interaction.user.name = "Owner"
        interaction.user.display_name = "Owner"
        interaction.channel_id = channel_id
        interaction.channel = MagicMock()
        interaction.channel.id = channel_id
        interaction.channel.category_id = None
        interaction.channel.parent_id = None
        interaction.channel.parent = None
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    def test_role_sidecar_registry_resolution_and_immutability(self):
        """Verify get_role_sidecar_jobs resolves zero/vulcan/ivy registries and returns fresh copies."""
        import os

        from tools.bridge_state import get_active_agent_role, get_role_sidecar_jobs

        expected_keys = {
            "zero": {"list", "dream", "doctor", "rollover", "sync_index"},
            "vulcan": {"list", "queue_check"},
            "ivy": {"list", "dream", "doctor", "rollover", "sync_index", "sync_player_map"},
        }
        for role_name, keys in expected_keys.items():
            jobs = get_role_sidecar_jobs(role_name)
            self.assertEqual(set(jobs.keys()), keys)
            for spec in jobs.values():
                self.assertIsInstance(spec["description"], str)
                self.assertTrue(spec["description"])
                self.assertIsInstance(spec["cmd"], list)
                self.assertTrue(all(isinstance(part, str) for part in spec["cmd"]))
                self.assertIsInstance(spec["timeout"], int)
                self.assertGreater(spec["timeout"], 0)

        # Mutating returned registry must not corrupt subsequent lookups
        mutated = get_role_sidecar_jobs("vulcan")
        mutated["queue_check"]["cmd"].append("--mutated")
        mutated["injected"] = {"description": "bad", "cmd": ["echo"], "timeout": 1}
        fresh = get_role_sidecar_jobs("vulcan")
        self.assertNotIn("injected", fresh)
        self.assertNotIn("--mutated", fresh["queue_check"]["cmd"])

        # Env-based default role resolution (AGENT_ROLE -> ZERO_AGENT_ROLE -> is_vulcan_agent)
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy", "ZERO_AGENT_ROLE": ""}, clear=False):
            self.assertEqual(get_active_agent_role(), "ivy")
            self.assertIn("sync_player_map", get_role_sidecar_jobs())

        with patch.dict(os.environ, {"AGENT_ROLE": "", "ZERO_AGENT_ROLE": "vulcan"}, clear=False):
            self.assertEqual(get_active_agent_role(), "vulcan")
            self.assertEqual(set(get_role_sidecar_jobs().keys()), {"list", "queue_check"})

        with patch.dict(os.environ, {"AGENT_ROLE": "", "ZERO_AGENT_ROLE": ""}, clear=False), \
             patch("tools.bridge_state.is_vulcan_agent", return_value=True):
            self.assertEqual(get_active_agent_role(), "vulcan")

        with patch.dict(os.environ, {"AGENT_ROLE": "", "ZERO_AGENT_ROLE": ""}, clear=False), \
             patch("tools.bridge_state.is_vulcan_agent", return_value=False):
            self.assertEqual(get_active_agent_role(), "zero")

    async def test_slash_run_autocomplete_filtering_by_role(self):
        """Verify slash_run_autocomplete filters per active role and caps at 25 choices."""
        from tools import bridge

        interaction = self._make_home_interaction(bridge.OWNER_USER_ID, bridge.TARGET_CHANNEL_ID)

        with patch("tools.bridge.get_active_agent_role", return_value="ivy"):
            choices_all = await bridge.slash_run_autocomplete(interaction, "")
            values_all = [c.value for c in choices_all]
            self.assertEqual(
                values_all,
                ["list", "dream", "doctor", "rollover", "sync_index", "sync_player_map"],
            )
            choices_sync = await bridge.slash_run_autocomplete(interaction, "sync")
            self.assertEqual([c.value for c in choices_sync], ["sync_index", "sync_player_map"])

        with patch("tools.bridge.get_active_agent_role", return_value="vulcan"):
            choices_vulcan = await bridge.slash_run_autocomplete(interaction, "queue")
            self.assertEqual([c.value for c in choices_vulcan], ["queue_check"])

        with patch("tools.bridge.get_active_agent_role", return_value="zero"):
            choices_zero = await bridge.slash_run_autocomplete(interaction, "")
            self.assertLessEqual(len(choices_zero), 25)
            zero_values = [c.value for c in choices_zero]
            # Role sidecar jobs appear deduplicated even if also in ON_DEMAND_TRIGGERS (e.g. doctor)
            self.assertEqual(zero_values.count("doctor"), 1)
            self.assertIn("sync_index", zero_values)
            choices_hb = await bridge.slash_run_autocomplete(interaction, "heartbeat")
            self.assertEqual([c.value for c in choices_hb], ["heartbeat"])

    async def test_slash_run_list_exec_timeout_and_unknown_job(self):
        """Verify /run handles list, async subprocess execution + truncation, timeout kill/reap, and unknown jobs."""
        from tools import bridge

        interaction = self._make_home_interaction(bridge.OWNER_USER_ID, bridge.TARGET_CHANNEL_ID)

        # 1. list displays active role jobs without spawning subprocesses
        with patch("tools.bridge.get_active_agent_role", return_value="vulcan"), \
             patch("tools.bridge.asyncio.create_subprocess_exec", new_callable=AsyncMock) as mock_exec:
            await bridge.slash_run.callback(interaction, "list")
            mock_exec.assert_not_awaited()
            interaction.response.defer.assert_awaited_once()
            sent_list = interaction.followup.send.call_args[0][0]
            self.assertIn("vulcan", sent_list)
            self.assertIn("queue_check", sent_list)

        # 2. Registered job executes asynchronously via create_subprocess_exec and truncates long output cleanly
        interaction2 = self._make_home_interaction(bridge.OWNER_USER_ID, bridge.TARGET_CHANNEL_ID)
        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(("X" * 3500).encode("utf-8"), b""))
        fake_proc.kill = MagicMock()
        fake_proc.wait = AsyncMock(return_value=0)

        with patch("tools.bridge.get_active_agent_role", return_value="vulcan"), \
             patch("tools.bridge.asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as mock_exec:
            await bridge.slash_run.callback(interaction2, "queue_check")
            mock_exec.assert_awaited_once()
            args_called = mock_exec.call_args[0]
            self.assertEqual(list(args_called), ["python3", "/workspace/tools/forge.py", "status"])
            sent_out = interaction2.followup.send.call_args[0][0]
            self.assertLessEqual(len(sent_out), 2000)
            self.assertIn("```text", sent_out)
            self.assertIn("[truncated]", sent_out)

        # 3. Timeout kills and reaps the child process
        interaction3 = self._make_home_interaction(bridge.OWNER_USER_ID, bridge.TARGET_CHANNEL_ID)
        slow_proc = MagicMock()
        slow_proc.returncode = None
        slow_proc.communicate = AsyncMock(side_effect=TimeoutError())
        slow_proc.kill = MagicMock()
        slow_proc.wait = AsyncMock(return_value=-9)

        with patch("tools.bridge.get_active_agent_role", return_value="ivy"), \
             patch("tools.bridge.asyncio.create_subprocess_exec", new=AsyncMock(return_value=slow_proc)):
            await bridge.slash_run.callback(interaction3, "doctor")
            slow_proc.kill.assert_called_once()
            slow_proc.wait.assert_awaited_once()
            sent_timeout = interaction3.followup.send.call_args[0][0]
            self.assertIn("timed out", sent_timeout)

        # 4. Unknown job rejected cleanly (and non-zero roles do not fall back to Zero ON_DEMAND_TRIGGERS)
        interaction4 = self._make_home_interaction(bridge.OWNER_USER_ID, bridge.TARGET_CHANNEL_ID)
        with patch("tools.bridge.get_active_agent_role", return_value="vulcan"):
            await bridge.slash_run.callback(interaction4, "heartbeat")
            sent_unknown = interaction4.followup.send.call_args[0][0]
            self.assertIn("Unknown job `heartbeat`", sent_unknown)
            self.assertIn("queue_check", sent_unknown)

        # 5. Unauthorized caller & non-home channel rejected ephemerally before defer()
        non_owner = self._make_home_interaction(999111222, bridge.TARGET_CHANNEL_ID)
        await bridge.slash_run.callback(non_owner, "list")
        non_owner.response.defer.assert_not_awaited()
        non_owner.response.send_message.assert_awaited_once()
        self.assertTrue(non_owner.response.send_message.call_args[1].get("ephemeral"))

        non_home = self._make_home_interaction(bridge.OWNER_USER_ID, 1534452820995080192)
        await bridge.slash_run.callback(non_home, "list")
        non_home.response.defer.assert_not_awaited()
        non_home.response.send_message.assert_awaited_once()
        self.assertTrue(non_home.response.send_message.call_args[1].get("ephemeral"))


class TestBridgeDecisionCardWake(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        from tools import bridge
        bridge._DISPATCHED_DECISION_WAKES.clear()

    def tearDown(self):
        from tools import bridge
        bridge._DISPATCHED_DECISION_WAKES.clear()

    def _make_button_interaction(self, custom_id: str, channel_id: int):
        import discord
        interaction = MagicMock()
        interaction.id = 888999111
        interaction.type = discord.InteractionType.component
        interaction.user = MagicMock()
        interaction.user.id = 179407724335988736
        interaction.user.name = "Owner"
        interaction.user.display_name = "Owner"
        interaction.channel_id = channel_id
        interaction.channel = MagicMock()
        interaction.channel.id = channel_id
        interaction.data = {"custom_id": custom_id}
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        interaction.message = MagicMock()
        interaction.message.embeds = []
        interaction.message.content = "Decision Card"
        interaction.message.edit = AsyncMock()
        return interaction

    def _mock_db_ctx(self):
        mock_conn = MagicMock()
        mock_conn.execute.return_value.fetchone.return_value = None
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_conn
        mock_ctx.__exit__.return_value = False
        return mock_ctx

    async def test_approve_with_wake_prompt_dispatches_once_and_deduplicates(self):
        """Approved card with wake_prompt dispatches once with dec-wake-{decision_id} to res['channel_id'] and deduplicates replays."""
        from tools import bridge

        res_channel_id = 1544953279664889888
        interaction = self._make_button_interaction("forge_approve:dec-wake-101", bridge.TARGET_CHANNEL_ID)
        fake_view = MagicMock()
        fake_view.children = []
        exec_res = {
            "ok": True,
            "decision_id": "dec-wake-101",
            "handler_type": "shell",
            "channel_id": res_channel_id,
            "formatted_card": "Approved",
            "wake_prompt": "Continue post-approval step.",
        }

        with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
             patch("tools.forge.execute_decision", return_value=exec_res), \
             patch("discord.ui.View.from_message", return_value=fake_view), \
             patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock) as mock_dispatch:
            await bridge.on_button_interaction(interaction)
            await bridge.on_button_interaction(interaction)

            mock_dispatch.assert_awaited_once_with(
                prompt="Continue post-approval step.",
                job_name="Decision Card Wake (dec-wake-101)",
                channel_id=res_channel_id,
                job_id="dec-wake-dec-wake-101",
            )

    async def test_approve_with_wake_prompt_falls_back_to_interaction_channel_id(self):
        """When res['channel_id'] is absent, wake dispatch falls back to interaction.channel_id."""
        from tools import bridge

        fallback_ch = 1544955535722545253
        interaction = self._make_button_interaction("forge_approve:dec-fb-202", fallback_ch)
        fake_view = MagicMock()
        fake_view.children = []
        exec_res = {
            "ok": True,
            "decision_id": "dec-fb-202",
            "handler_type": "wake",
            "formatted_card": "Approved",
            "wake_prompt": "Resume on chosen branch.",
        }

        with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
             patch("tools.forge.execute_decision", return_value=exec_res), \
             patch("discord.ui.View.from_message", return_value=fake_view), \
             patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock) as mock_dispatch:
            await bridge.on_button_interaction(interaction)

            mock_dispatch.assert_awaited_once_with(
                prompt="Resume on chosen branch.",
                job_name="Decision Card Wake (dec-fb-202)",
                channel_id=fallback_ch,
                job_id="dec-wake-dec-fb-202",
            )

    async def test_failed_and_fenced_approvals_suppress_wake(self):
        """Failed approvals (ok=False, wake_prompt_suppressed=True) and fenced results never trigger wake."""
        from tools import bridge

        fake_view = MagicMock()
        fake_view.children = []
        cases = [
            {
                "ok": False,
                "error": "Shell exit 1",
                "channel_id": bridge.TARGET_CHANNEL_ID,
                "formatted_card": "Failed",
                "wake_prompt_suppressed": True,
            },
            {
                "ok": False,
                "error": "Unexpected failure",
                "channel_id": bridge.TARGET_CHANNEL_ID,
                "formatted_card": "Failed",
                "wake_prompt": "Should never fire on failure",
            },
            {
                "ok": True,
                "fenced": True,
                "channel_id": bridge.TARGET_CHANNEL_ID,
                "formatted_card": "Fenced",
                "wake_prompt": "Should never fire when fenced",
            },
        ]

        for idx, res_payload in enumerate(cases):
            interaction = self._make_button_interaction(f"forge_approve:dec-fail-{idx}", bridge.TARGET_CHANNEL_ID)
            with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
                 patch("tools.forge.execute_decision", return_value=res_payload), \
                 patch("discord.ui.View.from_message", return_value=fake_view), \
                 patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock) as mock_dispatch:
                await bridge.on_button_interaction(interaction)
                mock_dispatch.assert_not_awaited()

    async def test_self_reload_and_dismiss_suppress_wake(self):
        """Self-reload approvals and forge_dismiss clicks never trigger wake."""
        from tools import bridge

        fake_view = MagicMock()
        fake_view.children = []

        # 1. Self-reload suppresses wake even if wake_prompt is present
        reload_interaction = self._make_button_interaction("forge_approve:dec-rel-1", bridge.TARGET_CHANNEL_ID)
        reload_res = {
            "ok": True,
            "handler_type": "bridge_reload",
            "target_agent": "zero",
            "channel_id": bridge.TARGET_CHANNEL_ID,
            "formatted_card": "Reloading",
            "wake_prompt": "Should not wake during self reload",
        }
        with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
             patch("tools.forge.execute_decision", return_value=reload_res), \
             patch("tools.forge._get_current_agent_key", return_value="zero"), \
             patch("tools.bridge._clear_reload_flags"), \
             patch("tools.bridge._execute_reload", new_callable=AsyncMock) as mock_reload, \
             patch("discord.ui.View.from_message", return_value=fake_view), \
             patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock) as mock_dispatch:
            await bridge.on_button_interaction(reload_interaction)
            mock_reload.assert_awaited_once()
            mock_dispatch.assert_not_awaited()

        # 2. Dismiss never triggers wake
        dismiss_interaction = self._make_button_interaction("forge_dismiss:dec-dis-1", bridge.TARGET_CHANNEL_ID)
        dismiss_res = {
            "ok": True,
            "status": "dismissed",
            "channel_id": bridge.TARGET_CHANNEL_ID,
            "formatted_card": "Dismissed",
            "wake_prompt": "Should not wake on dismiss",
        }
        with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
             patch("tools.forge.dismiss_decision", return_value=dismiss_res), \
             patch("discord.ui.View.from_message", return_value=fake_view), \
             patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock) as mock_dispatch:
            await bridge.on_button_interaction(dismiss_interaction)
            mock_dispatch.assert_not_awaited()

    async def test_wake_dispatch_error_does_not_break_card_update(self):
        """Dispatch failures are caught safely without breaking card status updates or poisoning dedup."""
        from tools import bridge

        interaction = self._make_button_interaction("forge_approve:dec-err-1", bridge.TARGET_CHANNEL_ID)
        fake_view = MagicMock()
        fake_view.children = []
        exec_res = {
            "ok": True,
            "handler_type": "wake",
            "channel_id": bridge.TARGET_CHANNEL_ID,
            "formatted_card": "Approved",
            "wake_prompt": "Wake agent",
        }

        with patch("tools.forge.get_db_connection", return_value=self._mock_db_ctx()), \
             patch("tools.forge.execute_decision", return_value=exec_res), \
             patch("discord.ui.View.from_message", return_value=fake_view), \
             patch("tools.bridge._dispatch_scheduled", new_callable=AsyncMock, side_effect=RuntimeError("queue down")):
            await bridge.on_button_interaction(interaction)

        interaction.message.edit.assert_awaited()
        self.assertNotIn("dec-wake-dec-err-1", bridge._DISPATCHED_DECISION_WAKES)

    async def test_dispatch_scheduled_dec_wake_fast_path_enqueues_without_sidecar_matching(self):
        """_dispatch_scheduled routes dec-wake-* directly to home_turn_queue without sidecar interceptors."""
        from tools import bridge

        fake_channel = MagicMock()
        fake_channel.id = bridge.TARGET_CHANNEL_ID
        with patch.object(bridge.bot, "get_channel", return_value=fake_channel), \
             patch.object(bridge.home_turn_queue, "put", new_callable=AsyncMock) as mock_put, \
             patch("tools.bridge.dispatch_scheduled_prompt", new_callable=AsyncMock) as mock_sched:
            await bridge._dispatch_scheduled(
                prompt="Check heartbeat status after approval",
                job_name="Decision Card Wake (dec-1)",
                channel_id=bridge.TARGET_CHANNEL_ID,
                job_id="dec-wake-dec-1",
            )
            mock_sched.assert_not_awaited()
            mock_put.assert_awaited_once()
            queued = mock_put.call_args[0][0]
            self.assertEqual(queued["prompt"], "Check heartbeat status after approval")
            self.assertEqual(queued["channel_id"], bridge.TARGET_CHANNEL_ID)
            self.assertEqual(queued["job_id"], "dec-wake-dec-1")
            self.assertIsNone(queued["model_override"])


def test_resolve_repo_root_ivy_prefers_opt_zero_when_present(tmp_path, monkeypatch):
    """Verify Ivy role/channel resolves /opt/zero/workspace when tools/bridge_state.py exists."""
    from tools import bridge

    opt_zero = tmp_path / "opt" / "zero" / "workspace"
    (opt_zero / "tools").mkdir(parents=True)
    (opt_zero / "tools" / "bridge_state.py").write_text("# stub\n", encoding="utf-8")

    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setenv("AGENT_ROLE", "ivy")
    assert bridge._resolve_repo_root("/app", opt_zero_workspace=opt_zero) == str(opt_zero)
    assert bridge._resolve_repo_root("/app/", opt_zero_workspace=opt_zero) == str(opt_zero)

    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1548196929308065893")
    assert bridge._resolve_repo_root(Path("/app"), opt_zero_workspace=opt_zero) == str(opt_zero)


def test_resolve_repo_root_ivy_falls_back_when_opt_zero_missing(tmp_path, monkeypatch):
    """Verify Ivy falls back to /workspace when /opt/zero/workspace/tools/bridge_state.py is absent."""
    from tools import bridge

    opt_zero = tmp_path / "opt" / "zero" / "workspace"
    opt_zero.mkdir(parents=True)

    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setenv("AGENT_ROLE", "ivy")
    assert bridge._resolve_repo_root("/app", opt_zero_workspace=opt_zero) == "/workspace"

    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.setenv("DISCORD_CHANNEL_ID", "1548196929308065893")
    assert bridge._resolve_repo_root("/app", opt_zero_workspace=opt_zero) == "/workspace"


def test_resolve_repo_root_zero_vulcan_and_non_app_defaults(tmp_path, monkeypatch):
    """Verify default Zero/Vulcan roles and non-/app paths preserve standard repo root resolution."""
    from tools import bridge

    opt_zero = tmp_path / "opt" / "zero" / "workspace"
    (opt_zero / "tools").mkdir(parents=True)
    (opt_zero / "tools" / "bridge_state.py").write_text("# stub\n", encoding="utf-8")

    for role in (None, "zero", "vulcan"):
        monkeypatch.delenv("AGENT_ROLE", raising=False)
        monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
        if role is not None:
            monkeypatch.setenv("AGENT_ROLE", role)
        assert bridge._resolve_repo_root("/app", opt_zero_workspace=opt_zero) == "/workspace"

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    local_dir = tmp_path / "repo" / "tools"
    assert bridge._resolve_repo_root(local_dir, opt_zero_workspace=opt_zero) == str(tmp_path / "repo")


if __name__ == "__main__":
    unittest.main()
