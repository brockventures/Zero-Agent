#!/usr/bin/env python3
"""Unit tests for #brief immediate typing indicator in tools/bridge_handlers.py."""

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import discord  # noqa: E402
import tools.bridge_handlers as bh  # noqa: E402
import tools.bridge_state as bs  # noqa: E402


class TestBriefTypingIndicatorRouting(unittest.IsolatedAsyncioTestCase):
    """Verify immediate typing indicator behavior on #brief message enqueue."""

    def setUp(self):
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

    def _make_brief_msg(self, content: str, *, msg_id: int = 9101) -> MagicMock:
        msg = MagicMock()
        msg.id = msg_id
        msg.type = discord.MessageType.default
        msg.channel = MagicMock()
        msg.channel.id = bs.BRIEF_CHANNEL_ID
        msg.channel.name = "brief"
        msg.channel.typing = AsyncMock()
        msg.author = MagicMock()
        msg.author.id = bs.OWNER_USER_ID
        msg.author.bot = False
        msg.author.display_name = "Owner"
        msg.author.name = "Owner"
        msg.content = content
        msg.created_at = MagicMock()
        msg.created_at.timestamp.return_value = time.time()
        msg.mentions = []
        msg.reference = None
        return msg

    async def test_typing_triggered_when_enqueue_returns_true_v2_context_manager(self):
        """Triggers immediate typing via _send_one_typing (discord.py v2 async CM) on enqueue."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Summarize my unread emails", msg_id=9101)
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

    async def test_typing_triggered_when_enqueue_returns_true_wrapped_typer(self):
        """Supports discord.py Typing objects exposing wrapped_typer()."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Check my calendar", msg_id=9102)
        typing_obj = MagicMock(spec=["wrapped_typer"])
        typing_obj.wrapped_typer = AsyncMock(return_value=None)
        msg.channel.typing = MagicMock(return_value=typing_obj)

        with patch("tools.bridge_handlers._enqueue_brief_discord_message", return_value=True):
            routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertTrue(routed)
        msg.channel.typing.assert_called_once_with()
        typing_obj.wrapped_typer.assert_awaited_once()

    async def test_typing_not_triggered_when_enqueue_returns_false(self):
        """Does not trigger typing when _enqueue_brief_discord_message returns False."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Should not enqueue", msg_id=9103)

        with patch("tools.bridge_handlers._enqueue_brief_discord_message", return_value=False):
            routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertFalse(routed)
        msg.channel.typing.assert_not_called()

    async def test_typing_exception_does_not_prevent_returning_true(self):
        """An exception from typing is swallowed and routing still returns True."""
        bot = self._make_brief_bot()
        msg = self._make_brief_msg("Draft agenda", msg_id=9104)
        msg.channel.typing = AsyncMock(side_effect=RuntimeError("Discord 429 rate limited"))

        with patch("tools.bridge_handlers._enqueue_brief_discord_message", return_value=True):
            routed = await bh._maybe_route_brief_channel_message(msg, bot, msg.content)

        self.assertTrue(routed)
        msg.channel.typing.assert_awaited_once()


class TestBriefNextStepDirectExecution(unittest.IsolatedAsyncioTestCase):
    """Verify owner-verified direct execution and cryptographic token minting for brief_next: buttons."""

    def setUp(self):
        self.orig_testing = os.environ.get("TESTING")
        os.environ["TESTING"] = "1"
        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)

        self.brief_state_dir = self.temp_path / "brief_state"
        self.brief_memory_dir = self.temp_path / "brief_memory"
        self.brief_state_dir.mkdir(parents=True, exist_ok=True)
        self.brief_memory_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_path = self.temp_path / "tasks.json"
        self.tasks_path.write_text(
            '[{"id": 42, "title": "Pay school fee", "status": "pending", "priority": 1, "due": "2026-12-01", "area": "personal", "tags": []}]',
            encoding="utf-8",
        )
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
                    "[safety]",
                    "dry_run = false",
                    "",
                    "[tasks]",
                    f'personal_tasks_path = "{self.tasks_path}"',
                    "",
                ]
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        if self.orig_testing is None:
            os.environ.pop("TESTING", None)
        else:
            os.environ["TESTING"] = self.orig_testing
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _make_interaction(
        self,
        custom_id: str,
        *,
        components: list,
        user_id: int | None = None,
        interaction_id: int = 77665544,
        embed_title: str = "Overdue Tasks",
        embed_desc: str = "Pay school fee was due Dec 1.",
    ) -> MagicMock:
        interaction = MagicMock()
        interaction.id = interaction_id
        interaction.type = discord.InteractionType.component
        interaction.data = {"custom_id": custom_id}
        interaction.user = MagicMock()
        interaction.user.id = bs.OWNER_USER_ID if user_id is None else user_id
        interaction.channel_id = bs.BRIEF_CHANNEL_ID
        interaction.message = MagicMock()
        interaction.message.components = components
        embed = MagicMock()
        embed.title = embed_title
        embed.description = embed_desc
        interaction.message.embeds = [embed]
        interaction.message.content = ""
        interaction.message.edit = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_archive_email_button_executes_directly_from_gmail_link(self):
        """Clicking 'Archive email' on a card with an Open in Gmail link archives immediately."""
        from discord.components import _component_factory

        tid = "18f9988776655443"
        row = _component_factory(
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": "Open in Gmail",
                        "url": f"https://mail.google.com/mail/u/0/#all/{tid}",
                    },
                    {"type": 2, "style": 2, "label": "Archive email", "custom_id": "brief_next:0:cafef00d"},
                    {"type": 2, "style": 2, "label": "Draft reply", "custom_id": "brief_next:1:cafef00d"},
                ],
            }
        )
        interaction = self._make_interaction(
            "brief_next:0:cafef00d",
            components=[row],
            embed_title="Newsletter Update",
            embed_desc="Weekly digest arrived.",
        )

        with patch(
            "tools.brief.actions.execute_action",
            return_value={"archived": True, "thread_id": tid},
        ) as mock_exec:
            result = await bh.handle_brief_next_step_button_interaction(
                interaction,
                None,
                brief_config_path=self.brief_config_path,
                brief_state_dir=self.brief_state_dir,
                brief_memory_dir=self.brief_memory_dir,
                brief_secrets_path=None,
            )

        self.assertTrue(result["ok"])
        self.assertTrue(result["direct_executed"])
        self.assertEqual(result["action"], "gmail.archive_thread")
        self.assertEqual(result["thread_id"], tid)
        mock_exec.assert_called_once()
        call_args = mock_exec.call_args.args
        self.assertEqual(call_args[0], "gmail.archive_thread")
        self.assertEqual(call_args[1], {"thread_id": tid})

        edited_view = interaction.edit_original_response.call_args.kwargs["view"]
        children = list(edited_view.children)
        self.assertEqual(children[0].label, "Open in Gmail")
        self.assertFalse(children[0].disabled)
        self.assertEqual(children[1].label, "Archived")
        self.assertTrue(children[1].disabled)
        self.assertEqual(children[2].label, "Draft reply")
        self.assertFalse(children[2].disabled)

        interaction.followup.send.assert_awaited_once()
        self.assertEqual(interaction.followup.send.call_args.args[0], "Archived Gmail thread.")
        self.assertTrue(interaction.followup.send.call_args.kwargs.get("ephemeral"))

        # No queue event should be created when archived directly.
        from tools.brief.config import BriefConfig
        from tools.brief.queue import BriefQueue

        cfg = BriefConfig.load(
            config_path=self.brief_config_path,
            state_dir=self.brief_state_dir,
            memory_dir=self.brief_memory_dir,
            secrets_path=None,
        )
        queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
        queue.init_db()
        self.assertIsNone(queue.claim_next_event())

    async def test_archive_email_missing_modify_scope_reports_reauth_and_keeps_button_enabled(self):
        """Missing gmail.modify scope reports clear re-auth guidance without disabling button."""
        from discord.components import _component_factory

        tid = "18f1234567890abc"
        row = _component_factory(
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": "Open in Gmail",
                        "url": f"https://mail.google.com/mail/u/0/#all/{tid}",
                    },
                    {"type": 2, "style": 2, "label": "Archive email", "custom_id": "brief_next:0:beef1234"},
                ],
            }
        )
        interaction = self._make_interaction("brief_next:0:beef1234", components=[row])

        with patch(
            "tools.brief.actions.execute_action",
            side_effect=RuntimeError("Google OAuth token is missing required scope https://www.googleapis.com/auth/gmail.modify"),
        ):
            result = await bh.handle_brief_next_step_button_interaction(
                interaction,
                None,
                brief_config_path=self.brief_config_path,
                brief_state_dir=self.brief_state_dir,
                brief_memory_dir=self.brief_memory_dir,
                brief_secrets_path=None,
            )

        self.assertFalse(result["ok"])
        interaction.edit_original_response.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        self.assertIn("gmail.modify", interaction.followup.send.call_args.args[0])

    async def test_reschedule_button_mints_token_and_executes_without_second_approval(self):
        """Non-archive next-step click mints single-use token so gate executes immediately."""
        import json
        import re
        import sqlite3

        from discord.components import _component_factory
        from tools.brief.config import BriefConfig
        from tools.brief.gate import BriefApprovalGate, write_proposal_atomic
        from tools.brief.queue import BriefQueue

        row = _component_factory(
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 2,
                        "label": "Reschedule overdue tasks",
                        "custom_id": "brief_next:0:dead1234",
                    }
                ],
            }
        )
        interaction = self._make_interaction("brief_next:0:dead1234", components=[row])

        result = await bh.handle_brief_next_step_button_interaction(
            interaction,
            None,
            brief_config_path=self.brief_config_path,
            brief_state_dir=self.brief_state_dir,
            brief_memory_dir=self.brief_memory_dir,
            brief_secrets_path=None,
        )

        self.assertTrue(result["ok"])
        cfg = BriefConfig.load(
            config_path=self.brief_config_path,
            state_dir=self.brief_state_dir,
            memory_dir=self.brief_memory_dir,
            secrets_path=None,
        )
        queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
        claimed = queue.claim_next_event()
        self.assertIsNotNone(claimed)
        body = claimed["body"]
        self.assertIn("[NEXT-STEP BUTTON CLICKED]: Reschedule overdue tasks", body)
        match = re.search(r"^\[OWNER_CONFIRM_TOKEN\]:\s*(\S+)\s*$", body, re.MULTILINE)
        self.assertIsNotNone(match)
        raw_token = match.group(1)

        # Raw token must never be stored in gate.db
        with sqlite3.connect(cfg.gate_db_path) as conn:
            token_rows = conn.execute("SELECT token_sha256 FROM owner_confirm_tokens").fetchall()
        self.assertEqual(len(token_rows), 1)
        self.assertNotEqual(token_rows[0][0], raw_token)

        # Simulate BRIEF writing the tasks.reschedule proposal with the token
        write_proposal_atomic(
            cfg.proposals_pending_dir,
            {
                "id": "prop-resched-from-button",
                "action": "tasks.reschedule",
                "args": {"task_id": 42, "due": "2026-12-08"},
                "reason": "Owner clicked Reschedule overdue tasks.",
                "expires_at": "2026-12-14T12:00:00-08:00",
                "from_session": "intake/discord/brief",
                "urgent": False,
                "owner_confirm_token": raw_token,
            },
        )

        staged_calls: list[dict] = []
        gate = BriefApprovalGate(
            cfg,
            stage_card_fn=lambda **kw: staged_calls.append(kw) or {"decision_id": "dec-unexpected"},
        )
        scan_res = gate.scan_pending_proposals()
        self.assertEqual(scan_res["auto_executed"], 1)
        self.assertEqual(scan_res["auto_executed_ids"], ["prop-resched-from-button"])
        self.assertEqual(scan_res["staged"], 0)
        self.assertEqual(staged_calls, [])

        updated_tasks = json.loads(self.tasks_path.read_text(encoding="utf-8"))
        self.assertEqual(updated_tasks[0]["due"], "2026-12-08")

    async def test_non_owner_click_never_mints_token_or_executes(self):
        """Unauthorized user click returns before minting any token or executing any action."""
        from discord.components import _component_factory

        row = _component_factory(
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": "Open in Gmail",
                        "url": "https://mail.google.com/mail/u/0/#all/18f0000000000001",
                    },
                    {"type": 2, "style": 2, "label": "Archive email", "custom_id": "brief_next:0:abcd0000"},
                ],
            }
        )
        interaction = self._make_interaction(
            "brief_next:0:abcd0000",
            components=[row],
            user_id=bs.OWNER_USER_ID + 123,
        )

        with patch("tools.brief.actions.execute_action") as mock_exec:
            result = await bh.handle_brief_next_step_button_interaction(
                interaction,
                None,
                brief_config_path=self.brief_config_path,
                brief_state_dir=self.brief_state_dir,
                brief_memory_dir=self.brief_memory_dir,
                brief_secrets_path=None,
            )

        self.assertEqual(result, {"ok": False, "error": "unauthorized"})
        mock_exec.assert_not_called()
        self.assertFalse((self.brief_state_dir / "gate.db").exists())


if __name__ == "__main__":
    unittest.main()
