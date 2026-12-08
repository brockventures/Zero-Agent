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


if __name__ == "__main__":
    unittest.main()
