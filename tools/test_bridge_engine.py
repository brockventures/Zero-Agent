# ruff: noqa: I001
"""
test_bridge_engine.py — Unit tests for TurnCoordinator & unified bridge execution engine.
"""

import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pathlib import Path
import sys
repo_root = str(Path(__file__).resolve().parent.parent)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)
elif sys.path[0] != repo_root:
    sys.path.remove(repo_root)
    sys.path.insert(0, repo_root)
from tools.bridge_engine import TurnCoordinator


class TestBridgeEngine(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p_vulcan = patch("tools.bridge_state.is_vulcan_agent", return_value=False)
        p_vulcan.start()
        self.addCleanup(p_vulcan.stop)
        self.reply_target = MagicMock()
        self.coordinator = TurnCoordinator(
            channel_id=1542081375287640084,
            prompt="Hello Zero",
            mode="home",
            reply_target=self.reply_target,
            status_msg=None,
            conv_id="conv-123",
        )

    def test_initialization(self):
        self.assertEqual(self.coordinator.channel_id, 1542081375287640084)
        self.assertEqual(self.coordinator.prompt, "Hello Zero")
        self.assertEqual(self.coordinator.delivery_target, self.reply_target)
        self.assertFalse(self.coordinator.escalated_to_thread)
        self.assertFalse(self.coordinator.timed_out)

    def test_touch_activity(self):
        old_time = self.coordinator.last_activity_time - 5.0
        self.coordinator.last_activity_time = old_time
        self.coordinator.touch_activity()
        self.assertGreater(self.coordinator.last_activity_time, old_time)

    def test_watchdog_timeout_evaluation(self):
        now = time.time()

        # Case 1: Active, nominal
        self.coordinator.turn_start_time = now - 10.0
        self.coordinator.last_activity_time = now - 5.0
        timed_out, reason = self.coordinator.check_watchdog_timeout(
            step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=1800.0
        )
        self.assertFalse(timed_out)
        self.assertEqual(reason, "")

        # Case 2: Step idle timeout (silence >= 90s)
        self.coordinator.last_activity_time = now - 95.0
        timed_out, reason = self.coordinator.check_watchdog_timeout(
            step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=1800.0
        )
        self.assertTrue(timed_out)
        self.assertIn("90s step idle", reason)
        self.assertEqual(self.coordinator.timeout_reason, reason)
        self.assertFalse(self.coordinator.is_hard_ceiling)

        # Case 3: Active turn running >= 1800s with recent activity (5s ago) MUST NOT be killed by wall-clock ceiling!
        self.coordinator.turn_start_time = now - 1805.0
        self.coordinator.last_activity_time = now - 5.0
        timed_out, reason = self.coordinator.check_watchdog_timeout(
            step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=1800.0
        )
        self.assertFalse(timed_out)
        self.assertEqual(reason, "")

        # Case 4: Turn running >= 1800s AND idle >= step_idle_timeout -> triggers hard ceiling if max_turn_ceiling > 0
        self.coordinator.turn_start_time = now - 1805.0
        self.coordinator.last_activity_time = now - 95.0
        timed_out, reason = self.coordinator.check_watchdog_timeout(
            step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=1800.0
        )
        self.assertTrue(timed_out)
        self.assertIn("1800s hard ceiling", reason)
        self.assertTrue(self.coordinator.is_hard_ceiling)

    def test_completion_cutoffs(self):
        now = time.time()

        # Case 1: Result event received >= 1.5s ago
        self.coordinator.result_received_at = now - 1.6
        self.coordinator.agent_response_done_at = None
        cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertTrue(cutoff)
        self.assertEqual(label, "Result event")

        # Case 2: Agent response DONE >= 15.0s ago AND quiescent
        self.coordinator.result_received_at = None
        self.coordinator.agent_response_done_at = now - 15.5
        self.coordinator.last_activity_time = now - 15.5
        cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertTrue(cutoff)
        self.assertIn("Agent response DONE", label)
        self.assertIn("15s quiescent", label)

        # Case 3: Agent response DONE recent (< 15.0s) -> Do not terminate prematurely!
        self.coordinator.result_received_at = None
        self.coordinator.agent_response_done_at = now - 2.0
        self.coordinator.last_activity_time = now - 1.0
        cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertFalse(cutoff)

        # Case 4: Background task pending -> Never cut off even if result received!
        self.coordinator.result_received_at = now - 5.0
        self.coordinator.conv_id = "conv-pending-test"
        with patch("tools.task_settle.get_turn_pending_tasks", return_value=["task-999"]):
            cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
            self.assertFalse(cutoff)
            self.assertEqual(label, "")

    def test_evaluate_completion_cutoffs_skips_disk_when_no_completion_timestamps(self):
        """Mid-turn ticks without result_received_at or agent_response_done_at must perform zero disk I/O."""
        self.coordinator.result_received_at = None
        self.coordinator.agent_response_done_at = None
        self.coordinator.conv_id = "conv-mid-turn"

        with patch("tools.task_settle.get_turn_pending_tasks") as mock_pending, \
             patch("tools.bridge_engine.check_transcript_turn_status") as mock_status:
            cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)

        self.assertFalse(cutoff)
        self.assertEqual(label, "")
        mock_pending.assert_not_called()
        mock_status.assert_not_called()

    def test_check_watchdog_timeout_throttles_runaway_tool_loop(self):
        """Runaway tool loop transcript check must be throttled to at most once every 5 seconds."""
        self.coordinator.conv_id = "conv-loop-throttle"
        self.coordinator.turn_start_time = 100.0
        self.coordinator.last_activity_time = 119.0
        self.coordinator._last_loop_check_ts = 0.0

        fake_now = [120.0]
        with patch("tools.bridge_engine.time.time", side_effect=lambda: fake_now[0]), \
             patch.object(self.coordinator, "refresh_activity_lease", return_value=False), \
             patch("tools.forge.check_runaway_tool_loop", return_value=(False, "")) as mock_loop:
            # First check at +20s into turn -> runs check_runaway_tool_loop
            timed_out, _ = self.coordinator.check_watchdog_timeout(
                step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=0.0
            )
            self.assertFalse(timed_out)
            self.assertEqual(mock_loop.call_count, 1)

            # 0.5s later (< 5.0s) -> throttled
            fake_now[0] = 120.5
            self.coordinator.last_activity_time = 120.0
            self.coordinator.check_watchdog_timeout(
                step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=0.0
            )
            self.assertEqual(mock_loop.call_count, 1)

            # 4.9s after first check (< 5.0s) -> still throttled
            fake_now[0] = 124.9
            self.coordinator.last_activity_time = 124.0
            self.coordinator.check_watchdog_timeout(
                step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=0.0
            )
            self.assertEqual(mock_loop.call_count, 1)

            # 5.1s after first check (>= 5.0s) -> runs again
            fake_now[0] = 125.1
            self.coordinator.last_activity_time = 125.0
            self.coordinator.check_watchdog_timeout(
                step_idle_timeout=90.0, turn_timeout_seconds=300.0, max_turn_ceiling=0.0
            )
            self.assertEqual(mock_loop.call_count, 2)

    def test_process_stream_events(self):
        # 1. init event
        init_ev = {"event": "init", "conversation_id": "conv-new-999"}
        with patch("tools.bridge_engine.set_channel_session_id") as mock_set_sess:
            self.coordinator.process_stream_event(init_ev)
            self.assertEqual(self.coordinator.conv_id, "conv-new-999")
            mock_set_sess.assert_called_once_with(self.coordinator.channel_id, "home", "conv-new-999")

        # 2. step_update for tool (resets agent_response_done_at and updates preview)
        self.coordinator.agent_response_done_at = time.time()
        tool_ev = {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "IN_PROGRESS",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": "python3 -m unittest"}},
            },
        }
        self.coordinator.process_stream_event(tool_ev)
        self.assertIsNone(self.coordinator.agent_response_done_at)
        self.assertIn("Running", self.coordinator.current_action)

        # 3. step_update for agent_response (tracks delta and sets completion on DONE)
        resp_ev_delta = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "IN_PROGRESS",
                "text_delta": "Working on it...",
            },
        }
        self.coordinator.process_stream_event(resp_ev_delta)
        self.assertTrue(self.coordinator.had_substantive_delta)
        self.assertEqual(self.coordinator.current_action, "Drafting response...")

        resp_ev_done = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
            },
        }
        self.coordinator.process_stream_event(resp_ev_done)
        self.assertIsNotNone(self.coordinator.agent_response_done_at)

        # 4. result event
        result_ev = {
            "event": "result",
            "result": {"conversation_id": "conv-new-999", "status": "SUCCESS"},
        }
        with patch("tools.bridge_engine.set_channel_session_id") as mock_set_sess:
            self.coordinator.process_stream_event(result_ev)
            mock_set_sess.assert_called_once_with(self.coordinator.channel_id, "home", "conv-new-999")
        self.assertIsNotNone(self.coordinator.result_received_at)
        self.assertEqual(self.coordinator.current_action, "Finalizing output...")

    def test_task_wait_leak_does_not_trigger_substantive_delta(self):
        """Verify that AGY WAITING_FOR_TASKS_OUTPUT chatter does not set had_substantive_delta or agent_response_done_at."""
        leak_ev = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "IN_PROGRESS",
                "text_delta": (
                    "<WAITING_FOR_TASKS_OUTPUT>\n"
                    "Wait for at least one of the background tasks to complete:\n"
                    "- d4e7469b-ec01-48bf-abc3-1ee1b05f8c8e/task-818</WAITING_FOR_TASKS_OUTPUT>"
                ),
            },
        }
        self.coordinator.process_stream_event(leak_ev)
        self.assertFalse(self.coordinator.had_substantive_delta)

        done_ev = {
            "event": "step_update",
            "step_update": {
                "step_type": "agent_response",
                "state": "DONE",
            },
        }
        self.coordinator.process_stream_event(done_ev)
        # agent_response_done_at must remain None so quiescent cutoff does not fire during background task!
        self.assertIsNone(self.coordinator.agent_response_done_at)

    @patch("tools.bridge_engine.diagnose_process_tree")
    def test_probe_process_wedge(self, mock_diag):
        now = time.time()
        # Case 1: Silence < 45s -> No probe
        self.coordinator.last_activity_time = now - 10.0
        self.assertFalse(self.coordinator.probe_process_wedge(1234))
        mock_diag.assert_not_called()

        # Case 2: Silence >= 45s, not interactive stdin
        self.coordinator.last_activity_time = now - 50.0
        self.coordinator.last_probe_time = now - 15.0
        mock_diag.return_value = {"is_interactive_stdin": False}
        self.assertFalse(self.coordinator.probe_process_wedge(1234))
        mock_diag.assert_called_once()

        # Case 3: Silence >= 45s, interactive stdin detected!
        mock_diag.reset_mock()
        mock_diag.return_value = {
            "is_interactive_stdin": True,
            "summary": "Process wedged waiting on interactive STDIN",
            "culprit": {"name": "npx nxapi", "pid": 1235, "wchan": "n_tty_read"},
        }
        self.coordinator.last_probe_time = now - 15.0
        self.assertTrue(self.coordinator.probe_process_wedge(1234))
        self.assertTrue(self.coordinator.timed_out)
        self.assertIsNotNone(self.coordinator.wedged_diagnostic)

    def test_format_diagnostic_beacon(self):
        # Wedged
        self.coordinator.wedged_diagnostic = {
            "summary": "Wedged on interactive input",
            "culprit": {"name": "test_cmd", "pid": 555, "wchan": "n_tty_read"},
        }
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555)
        self.assertIn("Subprocess Wedged on Interactive Input", beacon)
        self.assertIn("test_cmd", beacon)

        # Timed out (generic / turn timeout)
        self.coordinator.wedged_diagnostic = None
        self.coordinator.timed_out = True
        self.coordinator.timeout_reason = None
        self.coordinator.is_hard_ceiling = False
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555, turn_timeout_seconds=300)
        self.assertIn("Turn Timed Out", beacon)
        self.assertIn("300s", beacon)

        # Timed out (step idle)
        self.coordinator.timeout_reason = "150s step idle"
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555, turn_timeout_seconds=300)
        self.assertIn("Turn Timed Out (Step Inactivity)", beacon)
        self.assertIn("150s step idle", beacon)

        # Timed out (hard ceiling)
        self.coordinator.is_hard_ceiling = True
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555, turn_timeout_seconds=300)
        self.assertIn("Turn Timed Out (Hard Ceiling)", beacon)

        # API Failure (exit code 3)
        self.coordinator.timed_out = False
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555, returncode=3)
        self.assertIn("Model API Failure (CLI Exit Code 3)", beacon)

        # Process exit non-zero
        beacon = self.coordinator.format_diagnostic_beacon(proc_pid=555, returncode=137)
        self.assertIn("Process terminated with exit code 137", beacon)

    def test_handle_line(self):
        # 1. JSON line
        json_line = '{"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "view_file", "tool_info": {"parameters": {"AbsolutePath": "/test/file.py"}}}}'
        ev = self.coordinator.handle_line(json_line)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.get("event"), "step_update")
        self.assertIn("Reading: file.py", self.coordinator.current_action)

        # 2. Terminal action bullet
        bullet_line = "● Fetching git commit status..."
        self.coordinator.handle_line(bullet_line)
        self.assertEqual(self.coordinator.current_action, bullet_line)

        # 3. AGY_ERROR line
        agy_err_line = 'AGY_ERROR: {"canonical_status": "RESOURCE_EXHAUSTED", "code": 429, "retryable": false, "error_id": "err-1", "short_error": "Rate limit"}'
        self.coordinator.handle_line(agy_err_line)
        self.assertIsNotNone(self.coordinator.last_agy_error)
        self.assertEqual(self.coordinator.last_agy_error.get("code"), 429)

    async def test_update_status_ticker(self):
        mock_msg = AsyncMock()
        self.coordinator.status_msg = mock_msg
        self.coordinator.current_action = "\x1b[32mSearching files...\x1b[0m"

        # Disabled ticker
        self.coordinator.last_status_edit = time.time() - 2.0
        updated = await self.coordinator.update_status_ticker(ticker_enabled=False)
        self.assertFalse(updated)
        mock_msg.edit.assert_not_awaited()

        # Enabled ticker
        updated = await self.coordinator.update_status_ticker(ticker_enabled=True)
        self.assertTrue(updated)
        mock_msg.edit.assert_awaited_once_with(content="⏳ *Searching files...*")

    @patch("tools.bridge_engine.harvest_transcript_response")
    def test_harvest_fallback(self, mock_harvest):
        # Case 1: Nominal substantive text
        res, was_harvested = self.coordinator.harvest_fallback("Hello Ryan")
        self.assertEqual(res, "Hello Ryan")
        self.assertFalse(was_harvested)
        mock_harvest.assert_not_called()

        # Case 2: External silence sentinel -> maps to [NO_REPLY]
        coord_ext = TurnCoordinator(
            channel_id=123, prompt="ping", mode="external", reply_target=self.reply_target, status_msg=None, conv_id=None
        )
        res, was_harvested = coord_ext.harvest_fallback("[NO_REPLY]")
        self.assertEqual(res, "[NO_REPLY]")
        self.assertFalse(was_harvested)

        # Case 2b: External [NO_REPLY] with post-drain PTY SIGTERM (exit code 255) -> stays [NO_REPLY]
        proc_sigterm = MagicMock()
        proc_sigterm.pid = 9814
        proc_sigterm.returncode = 255
        res_255, was_harvested_255 = coord_ext.harvest_fallback("[NO_REPLY]", proc=proc_sigterm)
        self.assertEqual(res_255, "[NO_REPLY]")
        self.assertFalse(was_harvested_255)

        # Case 3: Home empty output with recoverable transcript
        mock_harvest.return_value = "Recovered response text from disk."
        res, was_harvested = self.coordinator.harvest_fallback("")
        self.assertTrue(was_harvested)
        self.assertIn("Recovered from session transcript", res)
        self.assertIn("Recovered response text from disk.", res)

        # Case 4: Home empty output without transcript -> error beacon
        mock_harvest.return_value = None
        res, was_harvested = self.coordinator.harvest_fallback("")
        self.assertFalse(was_harvested)
        self.assertIn("⚠️ **Turn Incomplete:**", res)

    async def test_execute_stream_loop_success(self):
        reader = AsyncMock()
        lines = [
            b'{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command","tool_info":{"parameters":{"CommandLine":"ls"}}}}\n',
            b'{"event":"result","result":{"conversation_id":"conv-warm-222","status":"SUCCESS","response":"Loop test done"}}\n',
            b''
        ]
        line_iter = iter(lines)
        reader.readline = AsyncMock(side_effect=lambda: next(line_iter))

        parser = MagicMock()
        parser.get_final_response.return_value = "Loop test done"
        timer = MagicMock()
        proc = MagicMock()
        proc.pid = 9999

        with patch("tools.bridge_engine.set_channel_session_id") as mock_set_sess:
            resp = await self.coordinator.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": False},
            )
            mock_set_sess.assert_any_call(self.coordinator.channel_id, "home", "conv-warm-222")
        self.assertEqual(resp, "Loop test done")
        self.assertEqual(self.coordinator.conv_id, "conv-warm-222")

    async def test_execute_stream_loop_eof_with_agy_error(self):
        reader = AsyncMock()
        reader.readline = AsyncMock(return_value=b"")

        parser = MagicMock()
        timer = MagicMock()
        proc = MagicMock()
        proc.pid = 8888
        proc.returncode = 3

        agy_err = {
            "canonical_status": "RESOURCE_EXHAUSTED",
            "code": 429,
            "retryable": False,
            "error_id": "err-test-eof",
            "short_error": "Out of tokens",
        }
        mock_recycle = AsyncMock()

        resp = await self.coordinator.execute_stream_loop(
            proc=proc,
            stdout_reader=reader,
            stream_parser=parser,
            timer=timer,
            rules={"live_status_ticker_enabled": False},
            on_recycle=mock_recycle,
            get_last_agy_error=lambda: agy_err,
        )
        mock_recycle.assert_awaited_once()
        self.assertIn("⚠️ **Model API Failure (CLI Exit Code 3):**", resp)
        self.assertIn("Out of tokens", resp)

    @patch("tools.bridge_engine.update_beacon")
    @patch("tools.bridge_engine.clear_in_flight")
    def test_cleanup_process(self, mock_clear_in_flight, mock_update_beacon):
        from tools.bridge_engine import channel_active_procs
        proc = MagicMock()
        proc.returncode = 0
        channel_active_procs[self.coordinator.channel_id] = proc

        mock_br = MagicMock()
        mock_br.active_proc = proc

        self.coordinator.cleanup_process(proc=proc, br_module=mock_br)
        self.assertNotIn(self.coordinator.channel_id, channel_active_procs)
        self.assertIsNone(mock_br.active_proc)
        mock_clear_in_flight.assert_called_once_with(self.coordinator.channel_id)
        mock_update_beacon.assert_called_once_with("IDLE", "")


    async def test_execute_stream_loop_eof_with_steering(self):
        from tools.bridge_engine import steering_channels

        reader = AsyncMock()
        reader.readline = AsyncMock(return_value=b"")

        parser = MagicMock()
        timer = MagicMock()
        proc = MagicMock()
        proc.pid = 7777
        proc.returncode = -2  # SIGINT

        mock_recycle = AsyncMock()
        steering_channels.add(self.coordinator.channel_id)

        try:
            resp = await self.coordinator.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": False},
                on_recycle=mock_recycle,
            )
            # Returns empty string cleanly without raising RuntimeError
            self.assertEqual(resp, "")
            mock_recycle.assert_awaited_once_with(keep_conv_id=True)
        finally:
            steering_channels.discard(self.coordinator.channel_id)

    def test_dynamic_verb_pool_and_channel_awareness(self):
        from tools.bridge_engine import (
            CHANNEL_ACTIVITY_VERBS,
            GENERAL_ACTIVITY_VERBS,
            pick_activity_verb,
        )

        # General channel picks from GENERAL_ACTIVITY_VERBS and avoids immediate repeats
        prev = None
        for _ in range(15):
            v = pick_activity_verb("zero-chat")
            self.assertIn(v, GENERAL_ACTIVITY_VERBS)
            if prev is not None:
                self.assertNotEqual(v, prev)
            prev = v

        # Channel-aware pool includes specialized verbs (e.g. 3d-print, shopping)
        allowed_3d = set(CHANNEL_ACTIVITY_VERBS["3d-print"]) | set(GENERAL_ACTIVITY_VERBS)
        sampled_3d = {pick_activity_verb("3d-print") for _ in range(40)}
        self.assertTrue(sampled_3d.issubset(allowed_3d))
        self.assertTrue(sampled_3d & set(CHANNEL_ACTIVITY_VERBS["3d-print"]))

    async def test_multi_channel_active_presence_and_apply_bot_presence(self):
        import discord
        from tools.bridge_engine import (
            channel_active_presence,
            format_active_presence_text,
            register_active_presence,
            unregister_active_presence,
        )
        from tools.bridge_handlers import apply_bot_presence

        channel_active_presence.clear()
        try:
            # 1. Single channel active
            t1 = register_active_presence(101, "3d-print", verb="Slicing")
            self.assertEqual(t1, "Slicing in #3d-print...")

            # 2. Second channel starts concurrently -> combines both with general verb
            t2 = register_active_presence(102, "homelab", verb="Scheming")
            self.assertEqual(t2, "Scheming in #3d-print & #homelab...")

            # 3. Third channel starts concurrently -> shows all 3 when compact
            t3 = register_active_presence(103, "zero-ops", verb="Tinkering")
            self.assertEqual(t3, "Tinkering in #3d-print, #homelab & #zero-ops...")

            # 4. Fourth channel starts concurrently -> summarizes as +2 more
            t4 = register_active_presence(104, "shopping", verb="Crunching")
            self.assertEqual(t4, "Crunching in #3d-print, #homelab +2 more...")
            self.assertLessEqual(len(t4), 128)

            # 5. Finish channels 104, 103, 102 while 101 (#3d-print) is still running
            unregister_active_presence(104)
            unregister_active_presence(103)
            rem = unregister_active_presence(102)
            self.assertEqual(rem, "Slicing in #3d-print...")

            # Calling apply_bot_presence(bot) with custom_activity=None while 101 is still active
            # must preserve DND + "Slicing in #3d-print..." instead of resetting to idle
            mock_bot = MagicMock()
            mock_bot.is_ready.return_value = True
            mock_bot.change_presence = AsyncMock()
            await apply_bot_presence(mock_bot)
            mock_bot.change_presence.assert_awaited_once()
            call_kwargs = mock_bot.change_presence.call_args.kwargs
            self.assertEqual(call_kwargs["status"], discord.Status.dnd)
            self.assertEqual(call_kwargs["activity"].name, "Slicing in #3d-print...")

            # 6. Finish last channel -> returns None and restores idle presence
            self.assertIsNone(unregister_active_presence(101))
            self.assertIsNone(format_active_presence_text())
        finally:
            channel_active_presence.clear()

    def test_channel_active_reply_targets_lifecycle(self):
        from tools.bridge_engine import (
            channel_active_reply_targets,
            unregister_active_presence,
        )
        import tools.bridge_runner as br

        self.assertIs(br.channel_active_reply_targets, channel_active_reply_targets)

        mock_target = MagicMock()
        coord = TurnCoordinator(
            channel_id=987654321,
            prompt="Test active reply target",
            mode="home",
            reply_target=mock_target,
            status_msg=None,
            conv_id="conv-rt-1",
        )
        self.assertEqual(channel_active_reply_targets.get(987654321), mock_target)

        # Teardown clears it
        coord.teardown()
        self.assertNotIn(987654321, channel_active_reply_targets)

        # Unregister active presence also clears it
        channel_active_reply_targets[987654321] = mock_target
        unregister_active_presence(987654321)
        self.assertNotIn(987654321, channel_active_reply_targets)

    def test_reap_wedged_child_subprocesses_leaf_safety_and_thresholds(self):
        """Verify leaf-only reaping for /proc/fd FIFO traps and 30s STDIN wedges, protecting root/ancestors/daemons."""
        from tools.process_probe import reap_wedged_child_subprocesses

        # Nonexistent PID and short silence fail-safe
        self.assertEqual(reap_wedged_child_subprocesses(None, 20.0), [])
        self.assertEqual(reap_wedged_child_subprocesses(0, 20.0), [])
        self.assertEqual(reap_wedged_child_subprocesses(9999999, 20.0), [])
        self.assertEqual(reap_wedged_child_subprocesses(5000, 11.9), [])

        fake_diag = {
            "root_pid": 5000,
            "exists": True,
            "tree": [
                {"pid": 5000, "name": "agy", "cmdline": "/usr/local/bin/agy --print=turn", "wchan": "pipe_read", "is_waiting_stdin": False},
                {"pid": 5001, "name": "bash", "cmdline": "bash -c cat /proc/5000/fd/0", "wchan": "do_wait", "is_waiting_stdin": False, "is_waiting_child": True},
                {"pid": 5002, "name": "agy", "cmdline": "/usr/local/bin/agy --conversation=abc", "wchan": "n_tty_read", "is_waiting_stdin": True},
                {"pid": 5003, "name": "python3", "cmdline": "python3 /workspace/tools/bridge.py", "wchan": "n_tty_read", "is_waiting_stdin": True},
                {"pid": 5004, "name": "cat", "cmdline": "cat /proc/5000/fd/0", "wchan": "pipe_read", "is_waiting_stdin": False},
                {"pid": 5005, "name": "ssh", "cmdline": "ssh host1 ls", "wchan": "n_tty_read", "is_waiting_stdin": True},
            ],
        }

        def fake_children(pid):
            if pid == 5001:
                return [5004]
            return []

        def fake_age(pid):
            return {5004: 12.0, 5005: 20.0}.get(pid, 40.0)

        # At 15s silence: FIFO leaf 5004 (age 12s >= 10s) is reaped;
        # STDIN leaf 5005 (< 30s) is spared; root 5000, non-leaf 5001, agy 5002, bridge 5003 are spared.
        with patch("tools.process_probe.diagnose_process_tree", return_value=fake_diag), \
             patch("tools.process_probe.get_process_children", side_effect=fake_children), \
             patch("tools.process_probe.get_process_age", side_effect=fake_age), \
             patch("tools.process_probe.os.kill") as mock_kill:
            reaped = reap_wedged_child_subprocesses(5000, 15.0)

        self.assertEqual(len(reaped), 1)
        self.assertIn("PID 5004", reaped[0])
        self.assertIn("blocking /proc/fd pipe read", reaped[0])
        mock_kill.assert_called_once_with(5004, 9)

        # At 35s silence with leaf 5005 age 35s >= 30s: interactive STDIN leaf 5005 is also reaped
        with patch("tools.process_probe.diagnose_process_tree", return_value=fake_diag), \
             patch("tools.process_probe.get_process_children", side_effect=fake_children), \
             patch("tools.process_probe.get_process_age", return_value=35.0), \
             patch("tools.process_probe.os.kill", side_effect=[None, ProcessLookupError("gone")]) as mock_kill_35:
            reaped_35 = reap_wedged_child_subprocesses(5000, 35.0)

        # Both leaves attempted, 5005 succeeded, 5004 raised ProcessLookupError cleanly
        self.assertEqual(mock_kill_35.call_count, 2)
        killed_pids = {call.args[0] for call in mock_kill_35.call_args_list}
        self.assertEqual(killed_pids, {5004, 5005})
        self.assertEqual(len(reaped_35), 1)
        self.assertIn("PID 5005", reaped_35[0])

    @patch("tools.bridge_engine.diagnose_process_tree")
    @patch("tools.bridge_engine.reap_wedged_child_subprocesses")
    def test_probe_process_wedge_reaps_leaf_and_preserves_45s_probe(self, mock_reap, mock_diag):
        """Verify 12s leaf reaping touches activity without killing the turn, and does not starve >=45s probe."""
        now = time.time()
        self.coordinator.last_activity_time = now - 15.0
        self.coordinator.last_reap_probe_time = now - 12.0
        self.coordinator.last_probe_time = now - 12.0
        mock_reap.return_value = ["PID 9001 (cat: cat /proc/1/fd/0) [blocking /proc/fd pipe read]"]

        # Leaf reaped at 15s -> returns False, touches activity, does not time out
        old_activity = self.coordinator.last_activity_time
        result = self.coordinator.probe_process_wedge(1234)
        self.assertFalse(result)
        self.assertFalse(self.coordinator.timed_out)
        self.assertGreater(self.coordinator.last_activity_time, old_activity)
        mock_reap.assert_called_once()
        mock_diag.assert_not_called()

        # At >= 45s silence when leaf reaper finds nothing, 45s interactive stdin probe still fires independently
        mock_reap.reset_mock()
        mock_reap.return_value = []
        mock_diag.return_value = {
            "is_interactive_stdin": True,
            "summary": "Interactive prompt wait",
            "culprit": {"name": "ssh", "pid": 9002, "wchan": "n_tty_read"},
        }
        self.coordinator.last_activity_time = now - 50.0
        self.coordinator.last_reap_probe_time = now - 2.0  # throttled for reap, but 45s probe should STILL run
        self.coordinator.last_probe_time = now - 15.0

        self.assertTrue(self.coordinator.probe_process_wedge(1234))
        mock_reap.assert_not_called()
        mock_diag.assert_called_once()
        self.assertTrue(self.coordinator.timed_out)

    @patch("tools.bridge_engine.harvest_transcript_response")
    def test_harvest_fallback_filters_stale_wait_and_emits_checkpoint_receipt(self, mock_harvest):
        """Verify short (<160 char) stale wait narration is filtered on timeout and replaced with checkpoint receipt."""
        self.coordinator.timed_out = True
        self.coordinator.timeout_reason = "300s turn idle"

        for stale_msg in (
            "Waiting for the background build to finish.",
            "Running checks in the background now.",
            "Pausing tool calls while the task finishes.",
            "I will wait for it to complete.",
            "Launched the test suite now.",
        ):
            mock_harvest.return_value = stale_msg
            res, was_harvested = self.coordinator.harvest_fallback("", turn_timeout_seconds=300.0)
            self.assertFalse(was_harvested, f"Stale wait narration should not be harvested: {stale_msg}")
            self.assertIn("Turn Timed Out", res)
            self.assertIn("checkpoint", res.lower())
            self.assertIn("preserved on disk", res.lower())

        # Short stale wait streamed directly to output_response before timeout also falls back to harvest/checkpoint
        mock_harvest.return_value = None
        res_out_wait, was_harvested_out = self.coordinator.harvest_fallback(
            "I launched the command in the background.", turn_timeout_seconds=300.0
        )
        self.assertFalse(was_harvested_out)
        self.assertIn("checkpoint", res_out_wait.lower())

        # Long (>= 160 char) substantive transcript reply mentioning "in the background" IS preserved
        long_substantive = (
            "The deployment completed cleanly and all health checks passed. "
            "Note that the indexing job continues running in the background as a systemd service "
            "and all integration endpoints returned HTTP 200 OK."
        )
        self.assertGreaterEqual(len(long_substantive), 160)
        mock_harvest.return_value = long_substantive
        res_long, was_harvested_long = self.coordinator.harvest_fallback("", turn_timeout_seconds=300.0)
        self.assertTrue(was_harvested_long)
        self.assertIn(long_substantive, res_long)

        # Excluded channel (#baseball) still maps empty/timeout harvest to [NO_REPLY]
        mock_harvest.return_value = "Waiting for background task..."
        with patch("tools.bridge_engine.is_excluded_channel", return_value=True):
            res_excl, was_harvested_excl = self.coordinator.harvest_fallback("", turn_timeout_seconds=300.0)
        self.assertEqual(res_excl, "[NO_REPLY]")
        self.assertFalse(was_harvested_excl)

    def test_evaluate_completion_cutoffs_fast_transcript_completion(self):
        """Verify fast transcript completion triggers after 15s silence only when substantive and idle."""
        now = time.time()
        self.coordinator.result_received_at = None
        self.coordinator.agent_response_done_at = None
        self.coordinator.conv_id = "conv-fast-complete"

        # Before 15s silence -> zero disk I/O
        self.coordinator.last_activity_time = now - 14.9
        with patch("tools.task_settle.get_turn_pending_tasks") as mock_pending, \
             patch("tools.bridge_engine.check_transcript_turn_status") as mock_status:
            cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertFalse(cutoff)
        self.assertEqual(label, "")
        mock_pending.assert_not_called()
        mock_status.assert_not_called()

        # At >= 15s silence with completed substantive PLANNER_RESPONSE -> triggers fast completion
        self.coordinator.last_activity_time = now - 16.0
        with patch("tools.task_settle.get_turn_pending_tasks", return_value=[]), \
             patch(
                 "tools.bridge_engine.check_transcript_turn_status",
                 return_value={"is_complete": True, "content": "All tests pass.", "reason": "complete"},
             ):
            cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertTrue(cutoff)
        self.assertIn("Fast transcript completion", label)

        # Pending SDK task blocks fast completion
        with patch("tools.task_settle.get_turn_pending_tasks", return_value=["task-101"]), \
             patch("tools.bridge_engine.check_transcript_turn_status") as mock_status:
            cutoff, label = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertFalse(cutoff)
        mock_status.assert_not_called()

        # Active tool call or [NO_REPLY] blocks fast completion
        with patch("tools.task_settle.get_turn_pending_tasks", return_value=[]), \
             patch(
                 "tools.bridge_engine.check_transcript_turn_status",
                 return_value={"is_complete": False, "has_active_tool": True, "reason": "tool_calls_pending"},
             ):
            cutoff, _ = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertFalse(cutoff)

        with patch("tools.task_settle.get_turn_pending_tasks", return_value=[]), \
             patch(
                 "tools.bridge_engine.check_transcript_turn_status",
                 return_value={"is_complete": True, "content": "[NO_REPLY]", "reason": "no_reply"},
             ):
            cutoff, _ = self.coordinator.evaluate_completion_cutoffs(agent_done_window=15.0)
        self.assertFalse(cutoff)

    def test_system_message_clears_stale_completion_timers(self):
        """Verify system_message/system events (step_update or top-level, any state) clear stale completion timers."""
        # 1. step_update system_message with state=DONE
        self.coordinator.agent_response_done_at = time.time() - 20.0
        self.coordinator.result_received_at = time.time() - 5.0
        self.coordinator.current_action = "Drafting response..."
        self.coordinator.process_stream_event({
            "event": "step_update",
            "step_update": {"step_type": "system_message", "state": "DONE"},
        })
        self.assertIsNone(self.coordinator.agent_response_done_at)
        self.assertIsNone(self.coordinator.result_received_at)
        self.assertNotIn("None", self.coordinator.current_action)

        # 2. step_update case-insensitive SYSTEM_MESSAGE with IN_PROGRESS
        self.coordinator.agent_response_done_at = time.time() - 20.0
        self.coordinator.result_received_at = time.time() - 5.0
        self.coordinator.process_stream_event({
            "event": "step_update",
            "step_update": {"step_type": "SYSTEM_MESSAGE", "state": "IN_PROGRESS"},
        })
        self.assertIsNone(self.coordinator.agent_response_done_at)
        self.assertIsNone(self.coordinator.result_received_at)
        self.assertNotIn("None", self.coordinator.current_action)

        # 3. Top-level SYSTEM_MESSAGE containing a 'result' key must NOT fall through and arm result_received_at
        self.coordinator.agent_response_done_at = time.time() - 20.0
        self.coordinator.result_received_at = time.time() - 5.0
        self.coordinator.process_stream_event({
            "event": "SYSTEM_MESSAGE",
            "result": {"status": "SUCCESS", "conversation_id": "conv-sys-1"},
        })
        self.assertIsNone(self.coordinator.agent_response_done_at)
        self.assertIsNone(self.coordinator.result_received_at)

        # 4. Top-level 'system' event
        self.coordinator.agent_response_done_at = time.time() - 20.0
        self.coordinator.result_received_at = time.time() - 5.0
        self.coordinator.process_stream_event({
            "type": "system",
            "content": "Task wakeup delivered",
        })
        self.assertIsNone(self.coordinator.agent_response_done_at)
        self.assertIsNone(self.coordinator.result_received_at)


if __name__ == "__main__":
    unittest.main()


