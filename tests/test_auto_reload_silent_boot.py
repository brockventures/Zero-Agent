"""Unit tests for suppressing startup online check-ins on clean automatic bridge reloads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

repo_root = str(Path(__file__).resolve().parent.parent)
while "/workspace" in sys.path:
    sys.path.remove("/workspace")
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)
elif sys.path[0] != repo_root:
    sys.path.remove(repo_root)
    sys.path.insert(0, repo_root)

import tools.bridge_handlers as bh


class _RecordingQueue(asyncio.Queue):
    """Asyncio queue stub that supports optional persisted-turn loading."""

    def __init__(self, persisted_items: list[dict] | None = None) -> None:
        super().__init__()
        self._persisted_items = persisted_items or []
        self.load_persisted_calls = 0

    def load_persisted(self) -> list[dict]:
        self.load_persisted_calls += 1
        return list(self._persisted_items)


class TestShouldSuppressStartupCheckin(unittest.TestCase):
    def test_clean_auto_reload_cases_return_true(self) -> None:
        self.assertTrue(bh._should_suppress_startup_checkin("auto-reload", None))
        self.assertTrue(bh._should_suppress_startup_checkin("auto-reload", ""))
        self.assertTrue(bh._should_suppress_startup_checkin("auto-reload", "   \n\t "))
        self.assertTrue(bh._should_suppress_startup_checkin(" Auto-Reload ", None))
        self.assertTrue(bh._should_suppress_startup_checkin("AUTO-RELOAD", ""))

    def test_interrupted_prompt_or_non_auto_reload_returns_false(self) -> None:
        self.assertFalse(bh._should_suppress_startup_checkin("auto-reload", "Continue analyzing logs"))
        self.assertFalse(bh._should_suppress_startup_checkin("manual", None))
        self.assertFalse(bh._should_suppress_startup_checkin("slash-reload", ""))
        self.assertFalse(bh._should_suppress_startup_checkin("", None))
        self.assertFalse(bh._should_suppress_startup_checkin(None, None))  # type: ignore[arg-type]


class TestHandleOnReadyStartupCheckinSuppression(unittest.IsolatedAsyncioTestCase):
    async def _run_handle_on_ready(
        self,
        *,
        restart_intent_payload: object | None = None,
        interrupted_prompt: str | None = None,
        interrupted_attempts: int = 0,
        oom_reason: str | None = None,
        persisted_items: list[dict] | None = None,
        active_role: str = "zero",
    ) -> tuple[_RecordingQueue, Path, AsyncMock]:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            restart_intent_file = tmp_path / "restart_intent.json"
            sessions_file = tmp_path / "sessions.json"
            data_dir = tmp_path / "data"
            data_dir.mkdir(parents=True, exist_ok=True)

            if restart_intent_payload is not None:
                restart_intent_file.write_text(json.dumps(restart_intent_payload), encoding="utf-8")

            primary_channel = MagicMock()
            primary_channel.id = 1542081375287640084

            bot = MagicMock()
            bot.user = SimpleNamespace(id=999000111, name="TestBot")
            bot.get_channel = MagicMock(return_value=primary_channel)
            bot.fetch_channel = AsyncMock(return_value=primary_channel)

            turn_queue = _RecordingQueue(persisted_items=persisted_items)
            ext_turn_queue = _RecordingQueue()
            warm_history_mock = AsyncMock()

            orig_has_notified = bh.has_notified_ready
            orig_warmup_task = bh._fastembed_warmup_task
            bh.has_notified_ready = False
            bh._fastembed_warmup_task = None

            try:
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(bh, "RESTART_INTENT_FILE", restart_intent_file))
                    stack.enter_context(patch.object(bh, "SESSIONS_FILE", sessions_file))
                    stack.enter_context(patch.object(bh, "DATA_DIR", data_dir))
                    stack.enter_context(patch.object(bh, "sync_credentials"))
                    stack.enter_context(patch.object(bh, "update_beacon"))
                    stack.enter_context(patch.object(bh, "is_ivy_agent", return_value=(active_role == "ivy")))
                    stack.enter_context(patch.object(bh, "get_active_agent_role", return_value=active_role))
                    stack.enter_context(patch.object(bh, "get_primary_channel_id", return_value=1542081375287640084))
                    stack.enter_context(
                        patch.object(bh, "get_runtime_rules", return_value={"home_channel_ids": [1542081375287640084]})
                    )
                    stack.enter_context(
                        patch.object(
                            bh,
                            "recover_in_flight_turns_on_ready",
                            AsyncMock(return_value=(interrupted_prompt, interrupted_attempts)),
                        )
                    )
                    stack.enter_context(patch.object(bh, "detect_recent_container_oom", return_value=oom_reason))
                    stack.enter_context(patch.object(bh, "warmup_fastembed_embedder", AsyncMock(return_value=True)))
                    stack.enter_context(patch.object(bh, "warm_channel_history", warm_history_mock))
                    stack.enter_context(patch("tools.bridge_daemons.warmup_persistent_daemons", AsyncMock()))
                    stack.enter_context(patch("tools.forge.reconcile_forge_on_boot", MagicMock(return_value={})))
                    stack.enter_context(patch("tools.mcp_daemon.ensure_mcp_daemon_running"))
                    stack.enter_context(patch("tools.mcp_daemon.get_status", return_value={"pid": 1, "healthy": True}))
                    stack.enter_context(patch("tools.zero_mail_listener.ensure_mail_listener_running"))
                    stack.enter_context(
                        patch("tools.zero_mail_listener.get_status", return_value={"pid": 2, "target": "test"})
                    )
                    stack.enter_context(patch("tools.amazon_order_listener.ensure_amazon_listener_running"))
                    stack.enter_context(patch("tools.amazon_order_listener.get_status", return_value={"pid": 3}))
                    stack.enter_context(patch("tools.zero_health_server.ensure_health_server_running"))
                    stack.enter_context(
                        patch("tools.zero_health_server.get_status", return_value={"pid": 4, "port": 8080})
                    )
                    stack.enter_context(patch("tools.banana_watcher.ensure_banana_watcher_running"))
                    stack.enter_context(patch("tools.banana_watcher.get_daemon_status", return_value={"pid": 5}))
                    stack.enter_context(patch("tools.brief.config.is_kill_switch_active", return_value=True))

                    await bh.handle_on_ready(
                        bot=bot,
                        turn_queue=turn_queue,
                        ext_turn_queue=ext_turn_queue,
                        start_workers_fn=None,
                        start_scheduler_fn=None,
                    )
                    await asyncio.sleep(0)
                    if bh._fastembed_warmup_task is not None:
                        await bh._fastembed_warmup_task

                    intent_exists_after = restart_intent_file.exists()
                    has_notified_after = bh.has_notified_ready
            finally:
                bh.has_notified_ready = orig_has_notified
                bh._fastembed_warmup_task = orig_warmup_task

            self.assertTrue(has_notified_after)
            # Represent unlink result via sentinel Path existence check outside temp dir
            unlinked_marker = Path("unlinked" if not intent_exists_after else "still-exists")
            return turn_queue, unlinked_marker, warm_history_mock

    async def test_clean_auto_reload_suppresses_checkin_and_still_warms_history(self) -> None:
        turn_queue, intent_state, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload={"reason": "idle auto-reload", "initiator": "auto-reload"},
            interrupted_prompt=None,
        )

        self.assertTrue(turn_queue.empty())
        self.assertEqual(intent_state, Path("unlinked"))
        self.assertEqual(turn_queue.load_persisted_calls, 1)
        warm_history_mock.assert_awaited()

    async def test_clean_auto_reload_whitespace_case_and_blank_prompt_suppresses(self) -> None:
        turn_queue, intent_state, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload={"reason": "idle auto-reload", "initiator": " Auto-Reload "},
            interrupted_prompt="   \n\t  ",
        )

        self.assertTrue(turn_queue.empty())
        self.assertEqual(intent_state, Path("unlinked"))
        warm_history_mock.assert_awaited()

    async def test_auto_reload_with_interrupted_prompt_posts_startup_checkin(self) -> None:
        turn_queue, intent_state, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload={"reason": "idle auto-reload", "initiator": "auto-reload"},
            interrupted_prompt="Finish summarizing PR #42",
        )

        self.assertEqual(intent_state, Path("unlinked"))
        self.assertEqual(turn_queue.qsize(), 1)
        item = await turn_queue.get()
        self.assertIn("is online and ready.", item["prompt"])
        self.assertIn("Interrupted Task Prior to Reboot", item["prompt"])
        self.assertIn("(Planned Feature Deploy/Update)", item["prompt"])
        warm_history_mock.assert_awaited()

    async def test_manual_reload_posts_startup_checkin(self) -> None:
        turn_queue, intent_state, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload={"reason": "Operator /reload command", "initiator": "manual"},
            interrupted_prompt=None,
        )

        self.assertEqual(intent_state, Path("unlinked"))
        self.assertEqual(turn_queue.qsize(), 1)
        item = await turn_queue.get()
        self.assertIn("is online and ready.", item["prompt"])
        self.assertIn("Operator /reload command", item["prompt"])
        self.assertIn("(Planned Feature Deploy/Update)", item["prompt"])
        warm_history_mock.assert_awaited()

    async def test_cold_container_boot_posts_startup_checkin(self) -> None:
        turn_queue, _, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload=None,
            interrupted_prompt=None,
            oom_reason=None,
        )

        self.assertEqual(turn_queue.qsize(), 1)
        item = await turn_queue.get()
        self.assertIn("is online and ready.", item["prompt"])
        self.assertIn("(System/Container Boot)", item["prompt"])
        warm_history_mock.assert_awaited()

    async def test_non_dict_restart_intent_falls_back_without_suppressing(self) -> None:
        turn_queue, intent_state, warm_history_mock = await self._run_handle_on_ready(
            restart_intent_payload=["unexpected", "non-dict"],
            interrupted_prompt=None,
        )

        self.assertEqual(intent_state, Path("unlinked"))
        self.assertEqual(turn_queue.qsize(), 1)
        item = await turn_queue.get()
        self.assertIn("is online and ready.", item["prompt"])
        warm_history_mock.assert_awaited()


if __name__ == "__main__":
    unittest.main()
