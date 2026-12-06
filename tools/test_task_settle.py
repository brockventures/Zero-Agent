#!/usr/bin/env python3
# ruff: noqa: EXE001, I001, F401
"""
test_task_settle.py — Unit Tests for TaskSettle Supervisor Protocol.
"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sys
if "/workspace" not in sys.path:
    sys.path.insert(0, "/workspace")
from tools.task_settle import (
    evaluate_and_settle_turn,
    extract_turn_lines,
    get_turn_pending_tasks,
    is_task_completed,
    wait_for_tasks_to_settle,
)


class TestTaskSettle(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.conv_id = "test-conv-1234"
        self.conv_path = Path(self.test_dir) / self.conv_id
        self.logs_dir = self.conv_path / ".system_generated" / "logs"
        self.msgs_dir = self.conv_path / ".system_generated" / "messages"
        self.tasks_dir = self.conv_path / ".system_generated" / "tasks"

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.msgs_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_extract_turn_lines(self):
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "first prompt"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "first response"}),
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "second prompt"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "second response"}),
        ]
        extracted = extract_turn_lines(lines)
        self.assertEqual(len(extracted), 2)
        d = json.loads(extracted[0])
        self.assertEqual(d.get("content"), "second prompt")

    def test_get_turn_pending_tasks_empty_when_no_tasks(self):
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "run check"}),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "everything nominal"}),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, [])

    def test_get_turn_pending_tasks_finds_uncompleted_task(self):
        (self.tasks_dir / "task-999.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "start build"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-999\nTask Description: sleep 10",
            }),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Wait for background task to complete..."}),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, ["task-999"])

    def test_get_turn_pending_tasks_cleared_by_disk_message(self):
        (self.tasks_dir / "task-999.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "start build"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-999",
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        # Before message creation: pending
        self.assertEqual(get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir), ["task-999"])

        # Write completion message
        msg_file = self.msgs_dir / "msg-1.json"
        msg_payload = {
            "sender": "test-conv-1234/task-999",
            "content": 'Task id "test-conv-1234/task-999" finished with result: OK',
        }
        msg_file.write_text(json.dumps(msg_payload), encoding="utf-8")

        # After message creation: not pending
        self.assertEqual(get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir), [])

    def test_is_task_completed(self):
        self.assertFalse(is_task_completed(self.conv_id, "task-555", brain_dir=self.test_dir))

        msg_file = self.msgs_dir / "msg-555.json"
        msg_payload = {
            "sender": "test-conv-1234/task-555",
            "content": 'Task id "task-555" finished with exit code 0',
        }
        msg_file.write_text(json.dumps(msg_payload), encoding="utf-8")

        self.assertTrue(is_task_completed(self.conv_id, "task-555", brain_dir=self.test_dir))

    def test_cancellation_message_clears_pending_task(self):
        (self.tasks_dir / "task-246.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "run long test"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-246",
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        # Cancellation message written to disk
        msg_file = self.msgs_dir / "msg-cancel.json"
        msg_payload = {
            "sender": "test-conv-1234/task-246",
            "content": 'Task id "test-conv-1234/task-246" was canceled with result:\nTool execution was canceled',
        }
        msg_file.write_text(json.dumps(msg_payload), encoding="utf-8")

        # Canceled tasks are terminal and must be cleared so they do not hang pending
        self.assertTrue(is_task_completed(self.conv_id, "task-246", brain_dir=self.test_dir))
        self.assertEqual(get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir), [])

    async def test_wait_for_tasks_to_settle_success(self):
        # Simulate background task completing 0.2s later
        async def delayed_complete():
            await asyncio.sleep(0.15)
            msg_file = self.msgs_dir / "msg-async.json"
            msg_file.write_text(json.dumps({
                "sender": "test-conv-1234/task-async",
                "content": 'Task id "task-async" finished',
            }), encoding="utf-8")

        asyncio.create_task(delayed_complete())

        settled, elapsed, still_pending = await wait_for_tasks_to_settle(
            conv_id=self.conv_id,
            pending_tasks=["task-async"],
            brain_dir=self.test_dir,
            timeout_seconds=2.0,
            poll_interval=0.05,
        )
        self.assertTrue(settled)
        self.assertEqual(still_pending, [])
        self.assertLess(elapsed, 1.5)

    async def test_wait_for_tasks_to_settle_timeout(self):
        # Never completes
        settled, elapsed, still_pending = await wait_for_tasks_to_settle(
            conv_id=self.conv_id,
            pending_tasks=["task-neverending"],
            brain_dir=self.test_dir,
            timeout_seconds=0.2,
            poll_interval=0.05,
        )
        self.assertFalse(settled)
        self.assertEqual(still_pending, ["task-neverending"])
        self.assertGreaterEqual(elapsed, 0.2)

    async def test_evaluate_and_settle_turn_success(self):
        (self.tasks_dir / "task-777.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "fetch map"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-777",
            }),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Wait for background task to complete..."}),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        # Delayed completion
        async def delayed_complete():
            await asyncio.sleep(0.1)
            msg_file = self.msgs_dir / "msg-777.json"
            msg_file.write_text(json.dumps({
                "sender": "test-conv-1234/task-777",
                "content": 'Task id "task-777" finished with output: tile.png',
            }), encoding="utf-8")

        asyncio.create_task(delayed_complete())

        mock_reinvoke = AsyncMock(return_value="Here is the final map review with high resolution tiles.")

        was_settled, result = await evaluate_and_settle_turn(
            conv_id=self.conv_id,
            channel_id=123456,
            mode="external",
            status_msg=None,
            reply_target=None,
            reinvoke_coro_fn=mock_reinvoke,
            timeout_seconds=2.0,
            brain_dir=self.test_dir,
        )

        self.assertTrue(was_settled)
        self.assertEqual(result, "Here is the final map review with high resolution tiles.")

    async def test_evaluate_and_settle_preserves_substantive_on_auth_leak(self):
        (self.tasks_dir / "task-401.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "check status"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-401",
            }),
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Host 1 is fully up. Coordinators connected."}),
        ]
        tpath.write_text(chr(10).join(lines), encoding="utf-8")

        async def delayed_complete():
            await asyncio.sleep(0.1)
            msg_file = self.msgs_dir / "msg-auth-1.json"
            msg_file.write_text(json.dumps({
                "sender": "test-conv-1234/task-401",
                "content": 'Task id "task-401" finished',
            }), encoding="utf-8")
        asyncio.create_task(delayed_complete())

        auth_error = 'Error: Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF'
        mock_reinvoke = AsyncMock(return_value=auth_error)

        pre_settle_text = "Host 1 is fully up. Coordinators connected."
        was_settled, result = await evaluate_and_settle_turn(
            conv_id=self.conv_id,
            channel_id=123456,
            mode="home",
            status_msg=None,
            reply_target=None,
            reinvoke_coro_fn=mock_reinvoke,
            timeout_seconds=2.0,
            brain_dir=self.test_dir,
            current_text=pre_settle_text,
        )

        self.assertTrue(was_settled)
        self.assertEqual(result, pre_settle_text)

    def test_register_pending_tasks_and_dispatch_completed(self):
        from tools.task_settle import (
            register_pending_tasks,
            check_and_dispatch_completed_tasks,
            get_task_completion_details,
        )

        data_dir = Path(self.test_dir) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        # 1. Register pending task
        register_pending_tasks(
            conv_id=self.conv_id,
            channel_id=123456,
            mode="external",
            task_ids=["task-auto-1"],
            data_dir=data_dir,
        )

        pending_file = data_dir / "pending_sdk_tasks.json"
        self.assertTrue(pending_file.exists())
        pdata = json.loads(pending_file.read_text())
        self.assertEqual(pdata[self.conv_id]["task_ids"], ["task-auto-1"])

        # 2. Before completion: dispatch does nothing
        with patch("tools.outbox.queue_outbox_message") as mock_outbox:
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(dispatched, [])
            mock_outbox.assert_not_called()

        # 3. Simulate task completing with log and message
        log_file = self.tasks_dir / "task-auto-1.log"
        log_file.write_text("Starting step 1\nStep 1 OK\nBuild complete successfully\n")

        msg_file = self.msgs_dir / "msg-auto-1.json"
        msg_file.write_text(json.dumps({
            "sender": f"{self.conv_id}/task-auto-1",
            "content": f'Task id "{self.conv_id}/task-auto-1" finished with exit code 0',
        }))

        # 4. Dispatch should find it, queue outbox, and remove from pending
        with patch("tools.outbox.queue_outbox_message") as mock_outbox:
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["task_id"], "task-auto-1")
            mock_outbox.assert_called_once()
            call_kwargs = mock_outbox.call_args.kwargs
            self.assertEqual(call_kwargs["channel"], 123456)
            self.assertEqual(call_kwargs.get("msg_type"), "agent_turn")
            self.assertIn("Background Task Complete", call_kwargs["content"])
            self.assertIn("Build complete successfully", call_kwargs["content"])
            self.assertNotIn("Log File:", call_kwargs["content"])

        # 5. Pending file should now be cleared
        pdata_after = json.loads(pending_file.read_text())
        self.assertNotIn(self.conv_id, pdata_after)

    async def test_evaluate_and_settle_merges_substantive_pre_settle_with_settle_update(self):
        """Verify that a substantive pre-settle answer is not clobbered by a trailing settlement status update."""
        (self.tasks_dir / "task-501.log").write_text("running\n", encoding="utf-8")
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER", "content": "Why 50 FV?"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": "Tool is running as a background task with task id: test-conv-1234/task-501",
            }),
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "Skenes and Wheeler were given 50 FV because veterans lacked entries in prospect_roster_clocks.",
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        async def delayed_complete():
            await asyncio.sleep(0.1)
            msg_file = self.msgs_dir / "msg-merge-1.json"
            msg_file.write_text(json.dumps({
                "sender": "test-conv-1234/task-501",
                "content": 'Task id "task-501" finished',
            }), encoding="utf-8")
        asyncio.create_task(delayed_complete())

        pre_settle_text = "Skenes and Wheeler were given 50 FV because veterans lacked entries in prospect_roster_clocks."
        settle_receipt = "All background tasks settled cleanly: commit e5e00b2 pushed and DB rebuilt."
        mock_reinvoke = AsyncMock(return_value=settle_receipt)

        was_settled, result = await evaluate_and_settle_turn(
            conv_id=self.conv_id,
            channel_id=123456,
            mode="home",
            status_msg=None,
            reply_target=None,
            reinvoke_coro_fn=mock_reinvoke,
            timeout_seconds=2.0,
            brain_dir=self.test_dir,
            current_text=pre_settle_text,
        )

        self.assertTrue(was_settled)
        self.assertIn("Skenes and Wheeler were given 50 FV", result)
        self.assertIn("All background tasks settled cleanly: commit e5e00b2", result)
        self.assertEqual(result, f"{pre_settle_text}\n\n{settle_receipt}")


    def test_get_turn_pending_tasks_ignores_foreign_uuid_task(self):
        """Verify that foreign UUID task IDs from inspected logs are ignored."""
        from tools.task_settle import get_turn_pending_tasks

        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "Why was Ivy slow?",
            }),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": 'Tool is running as a background task with task id: "bad41297-bb6a-471b-a984-54c4e00a1fba"',
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, [])

    def test_ttl_timeout_drops_without_harvesting_response(self):
        """Verify that task expiration past 7200s TTL does NOT trigger harvest dispatch."""
        from tools.task_settle import (
            register_pending_tasks,
            check_and_dispatch_completed_tasks,
        )

        data_dir = Path(self.test_dir) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        register_pending_tasks(
            conv_id=self.conv_id,
            channel_id=123456,
            mode="home",
            task_ids=["task-old-1"],
            data_dir=data_dir,
        )

        p_file = data_dir / "pending_sdk_tasks.json"
        pdata = json.loads(p_file.read_text())
        import time
        pdata[self.conv_id]["registered_at"] = time.time() - 8000
        p_file.write_text(json.dumps(pdata))

        with patch("tools.outbox.queue_outbox_message") as mock_outbox:
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(dispatched, [])
            mock_outbox.assert_not_called()

        pdata_after = json.loads(p_file.read_text())
        self.assertNotIn(self.conv_id, pdata_after)

    def test_excluded_channel_blocks_outbox_harvest(self):
        """Verify that completed background tasks on excluded quarantine channels do not harvest transcript response."""
        from tools.task_settle import (
            register_pending_tasks,
            check_and_dispatch_completed_tasks,
        )

        data_dir = Path(self.test_dir) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        register_pending_tasks(
            conv_id=self.conv_id,
            channel_id=1548196929308065893,  # #baseball
            mode="home",
            task_ids=["task-bb-1"],
            data_dir=data_dir,
        )

        log_file = self.tasks_dir / "task-bb-1.log"
        log_file.write_text("All done\n")
        msg_file = self.msgs_dir / "msg-bb-1.json"
        msg_file.write_text(json.dumps({
            "sender": f"{self.conv_id}/task-bb-1",
            "content": 'Task id "task-bb-1" finished with exit code 0',
        }))

        with patch("tools.outbox.queue_outbox_message") as mock_outbox, \
             patch("tools.bridge_stream.harvest_transcript_response", return_value="Harvested message"):
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(len(dispatched), 1)
            # The task completion notification is sent, but harvest response is blocked due to quarantine
            self.assertEqual(mock_outbox.call_count, 1)
            self.assertIn("Background Task Complete", mock_outbox.call_args.kwargs["content"])

    def test_get_turn_pending_tasks_ignores_truncated_and_user_input_tasks(self):
        """Verify that task strings in USER_INPUT or carryforward prompts are never treated as tasks."""
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "type": "USER_INPUT",
                "source": "USER",
                "content": 'Tool is running as a background task with task id: bad41297-...`.\nSome carryforward prompt',
            }),
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "Zero is online and ready.",
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, [])

    def test_get_turn_pending_tasks_ignores_quoted_code_or_unprefixed_phantom_task(self):
        """Verify that reading a test file containing 'Tool is running as a background task with task id: task-999' does not trigger a phantom pending task."""
        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "Check bridge safety tests",
            }),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": 'Showing lines 1-60:\n42: self.assertTrue(is_internal_cli_leak("Tool is running as a background task with task id: task-999"))',
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, [])



    def test_dispatch_full_output_vs_tail_excerpt(self):
        from tools.task_settle import register_pending_tasks, check_and_dispatch_completed_tasks

        data_dir = Path(self.test_dir) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        # 1. Test short log: must return full output under **Output:**
        register_pending_tasks(
            conv_id=self.conv_id,
            channel_id=999001,
            mode="external",
            task_ids=["task-full-1"],
            data_dir=data_dir,
        )
        (self.tasks_dir / "task-full-1.log").write_text("Line 1: Alpha\nLine 2: Beta\nLine 3: Gamma\n")
        (self.msgs_dir / "msg-full-1.json").write_text(json.dumps({
            "sender": f"{self.conv_id}/task-full-1",
            "content": f"Task id \"{self.conv_id}/task-full-1\" finished with exit code 0",
        }))

        with patch("tools.outbox.queue_outbox_message") as mock_outbox:
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(len(dispatched), 1)
            msg = mock_outbox.call_args.kwargs["content"]
            self.assertIn("**Output:**", msg)
            self.assertNotIn("Output Excerpt", msg)
            self.assertIn("Line 1: Alpha\nLine 2: Beta\nLine 3: Gamma", msg)

        # 2. Test long log (>1200 chars): must return **Output (Tail Excerpt):**
        register_pending_tasks(
            conv_id=self.conv_id,
            channel_id=999001,
            mode="external",
            task_ids=["task-long-1"],
            data_dir=data_dir,
        )
        long_log = "\n".join(f"Row {i:04d}: data payload value {i * 7}" for i in range(200))
        (self.tasks_dir / "task-long-1.log").write_text(long_log)
        (self.msgs_dir / "msg-long-1.json").write_text(json.dumps({
            "sender": f"{self.conv_id}/task-long-1",
            "content": f"Task id \"{self.conv_id}/task-long-1\" finished with exit code 0",
        }))

        with patch("tools.outbox.queue_outbox_message") as mock_outbox:
            dispatched = check_and_dispatch_completed_tasks(brain_dir=self.test_dir, data_dir=data_dir)
            self.assertEqual(len(dispatched), 1)
            msg = mock_outbox.call_args.kwargs["content"]
            self.assertIn("**Output (Tail Excerpt):**", msg)
            self.assertIn("Row 0199:", msg)

    def test_get_turn_pending_tasks_large_multiturn_tail_and_single_turn_fallback(self):
        """Verify tail read skips old turns on >300KB multi-turn transcripts and falls back for >300KB single turns."""
        from tools.task_settle import _read_transcript_tail_for_active_turn

        (self.tasks_dir / "task-101.log").write_text("old\n", encoding="utf-8")
        (self.tasks_dir / "task-202.log").write_text("new\n", encoding="utf-8")
        (self.tasks_dir / "task-303.log").write_text("early\n", encoding="utf-8")

        tpath = self.logs_dir / "transcript.jsonl"
        filler = json.dumps({"type": "PLANNER_RESPONSE", "content": "p" * 4096}) + "\n"

        # 1. Multi-turn >300KB: turn 1 has an old uncompleted task + >300KB padding; turn 2 is at the tail
        turn1_header = "\n".join([
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "turn 1"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": f"Tool is running as a background task with task id: {self.conv_id}/task-101",
            }),
        ]) + "\n"
        turn2_tail = "\n".join([
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "turn 2"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": f"Tool is running as a background task with task id: {self.conv_id}/task-202",
            }),
        ]) + "\n"
        tpath.write_text(turn1_header + (filler * 85) + turn2_tail, encoding="utf-8")
        self.assertGreater(tpath.stat().st_size, 300_000)

        # Ensure tail helper finds turn 2 without calling full-file readlines()
        tail_lines = _read_transcript_tail_for_active_turn(tpath, chunk_bytes=262144)
        self.assertLess(len(tail_lines), 10)
        pending_multi = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending_multi, ["task-202"])

        # 2. Single-turn >300KB: turn boundary + task launch at byte 0 followed by >300KB with no later boundary
        single_turn_header = "\n".join([
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "big single turn"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": f"Tool is running as a background task with task id: {self.conv_id}/task-303",
            }),
        ]) + "\n"
        tpath.write_text(single_turn_header + (filler * 85), encoding="utf-8")
        self.assertGreater(tpath.stat().st_size, 300_000)

        # Must fall back to full read because no USER_INPUT/CHECKPOINT exists in the last 262144 bytes
        pending_single = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending_single, ["task-303"])

    def test_get_turn_pending_tasks_ignores_phantom_and_malformed_task_ids(self):
        """Verify phantom conv-prefixed, unprefixed, foreign, and malformed task IDs are rejected."""
        # Create a real task directory entry (without .log) for task-888 and a real log for task-999
        # but leave task-777 (conv-prefixed phantom) and task-666 (unprefixed phantom) absent on disk.
        # Also test task-74nTask / escaped \nTask from JSON dumps and foreign conv-id with matching local file.
        (self.tasks_dir / "task-888").mkdir(parents=True, exist_ok=True)
        (self.tasks_dir / "task-74nTask.log").write_text("bogus\n", encoding="utf-8")
        (self.tasks_dir / "task-555.log").write_text("local\n", encoding="utf-8")

        tpath = self.logs_dir / "transcript.jsonl"
        lines = [
            json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "inspect logs"}),
            json.dumps({
                "type": "GENERIC",
                "source": "MODEL",
                "content": (
                    f"Tool is running as a background task with task id: {self.conv_id}/task-777\n"
                    "Tool is running as a background task with task id: task-666\n"
                    f"Tool is running as a background task with task id: {self.conv_id}/task-74\\nTask\n"
                    f"Tool is running as a background task with task id: {self.conv_id}/task-74nTask\n"
                    f"Tool is running as a background task with task id: {self.conv_id}/task-auth-1\n"
                    "Tool is running as a background task with task id: foreign-conv-9999/task-555\n"
                    f"Tool is running as a background task with task id: {self.conv_id}/task-888"
                ),
            }),
        ]
        tpath.write_text("\n".join(lines), encoding="utf-8")

        pending = get_turn_pending_tasks(self.conv_id, brain_dir=self.test_dir)
        self.assertEqual(pending, ["task-888"])


if __name__ == "__main__":
    unittest.main()

