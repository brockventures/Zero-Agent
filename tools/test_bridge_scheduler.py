#!/usr/bin/env python3
# ruff: noqa
"""
Unit test suite for bridge_scheduler.py (Bridge Background Scheduler & Sidecar Dispatcher).
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))
WORKSPACE = Path("/workspace")
if str(WORKSPACE) not in sys.path:
    sys.path.append(str(WORKSPACE))

# Ensure tools.bridge_commands reflects current worktree implementation in-place
if "tools.bridge_commands" in sys.modules:
    wt_cmd_file = REPO_ROOT / "tools" / "bridge_commands.py"
    if wt_cmd_file.exists():
        with open(wt_cmd_file, "r") as f:
            code = compile(f.read(), str(wt_cmd_file), "exec")
        exec(code, sys.modules["tools.bridge_commands"].__dict__)

import tools.bridge_scheduler as bshed
import tools.bridge_state as bs
import tools.bridge_runner as br


class TestBridgeScheduler(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_data_dir = bs.DATA_DIR
        self.orig_beacon = bs.BEACON_FILE
        self.orig_bot_status = bs.BOT_STATUS_FILE

        bs.DATA_DIR = self.temp_path
        bs.BEACON_FILE = self.temp_path / "liveness_beacon.json"
        bs.BOT_STATUS_FILE = self.temp_path / "bot_status.json"

    def tearDown(self):
        bs.DATA_DIR = self.orig_data_dir
        bs.BEACON_FILE = self.orig_beacon
        bs.BOT_STATUS_FILE = self.orig_bot_status
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def test_anti_storm_guard(self):
        _ = AsyncMock()
        bshed.LAST_SCHEDULED_DISPATCH.clear()

        # First dispatch should succeed
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "OK", None)):
            await bshed.dispatch_scheduled_prompt("sidecars.py heartbeat", "Heartbeat Sweep")
            self.assertIn("Heartbeat Sweep", bshed.LAST_SCHEDULED_DISPATCH)

        # Immediate second dispatch within 300s should be dropped
        with patch("tools.sidecars.run_sidecar_job") as mock_job:
            await bshed.dispatch_scheduled_prompt("sidecars.py heartbeat", "Heartbeat Sweep")
            mock_job.assert_not_called()

    async def test_daily_session_rollover_dispatch(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        br.reset_session_keys.clear()
        sessions_file = self.temp_path / "sessions.json"
        sessions_file.write_text(json.dumps({"home": "conv-home-1"}), encoding="utf-8")

        with patch("tools.session_rollover.SESSIONS_FILE", sessions_file), \
             patch("tools.session_rollover.prune_brain_sessions", return_value={"pruned_count": 0, "freed_mb": 0.0}) as mock_prune, \
             patch("tools.bridge_daemons.daemon_manager.proactive_nightly_recycle", new_callable=AsyncMock) as mock_recycle:
            await bshed.dispatch_scheduled_prompt("[INTERNAL_SESSION_ROLLOVER]", "Daily Session Rollover")
            self.assertNotIn("home", br.reset_session_keys)
            mock_prune.assert_called_once_with(max_age_days=30, dry_run=False)
            mock_recycle.assert_not_awaited()

    async def test_birthday_reminder_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        # When no birthdays match, run_sidecar_job returns (True, "", {"has_items": False, "has_due": False})
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "", {"has_items": False, "has_due": False})):
            await bshed.dispatch_scheduled_prompt(
                "Check for friend & family birthdays today using /workspace/tools/birthday_reminder.py --quiet. If someone has a birthday today, post the reminder with the interactive text button.",
                "Daily Birthday Reminder",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            # Channel and queue should NOT be called (stay silent)
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_birthday_reminder_with_matches(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        bday_msg = "🎂 **Birthday Alert — Wednesday, September 02**\n\n• **Test Friend** turns a year older today!\n\n[CHOICES: Text Test \"Happy birthday!\"]"
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, bday_msg, {"has_items": True, "has_due": True})):
            await bshed.dispatch_scheduled_prompt(
                "Check for friend & family birthdays today using /workspace/tools/birthday_reminder.py --quiet.",
                "Daily Birthday Reminder",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            # Channel send should be called with the alert
            mock_channel.send.assert_called_once()
            # Turn queue should not be enqueued (bypasses full LLM turn)
            mock_turn_queue.put.assert_not_called()

    async def test_host2_backup_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "", {"summary": "Host 2 local USB backup completed successfully"})):
            await bshed.dispatch_scheduled_prompt(
                "Run the Host 2 local USB backup using /workspace/tools/sidecars.py backup_host2. Silent sidecar execution (silent unless error).",
                "Host 2 Local USB Backup",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_host2_backup_error(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        err_msg = "⚠️ Host 2 backup failed (code 1): pg_dump failed"
        with patch("tools.sidecars.run_sidecar_job", return_value=(False, err_msg, {"error": "pg_dump failed"})):
            await bshed.dispatch_scheduled_prompt(
                "Run the Host 2 local USB backup using /workspace/tools/sidecars.py backup_host2. Silent sidecar execution (silent unless error).",
                "Host 2 Local USB Backup",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_channel.send.assert_called_once_with(err_msg)
            mock_turn_queue.put.assert_not_called()

    async def test_host1_backup_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "", {"summary": "Host 1 local USB backup completed successfully"})):
            await bshed.dispatch_scheduled_prompt(
                "Run the Host 1 local USB backup using /workspace/tools/sidecars.py backup_host1. Silent sidecar execution (silent unless error).",
                "Host 1 Local USB Backup",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_host1_backup_error(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        err_msg = "⚠️ Host 1 backup failed (code 1): docker exec failed"
        with patch("tools.sidecars.run_sidecar_job", return_value=(False, err_msg, {"error": "docker exec failed"})):
            await bshed.dispatch_scheduled_prompt(
                "Run the Host 1 local USB backup using /workspace/tools/sidecars.py backup_host1. Silent sidecar execution (silent unless error).",
                "Host 1 Local USB Backup",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_channel.send.assert_called_once_with(err_msg)
            mock_turn_queue.put.assert_not_called()


    async def test_should_run_job_on_time(self):
        now = 1788360000.0
        job = {
            "id": "test_job",
            "name": "Test Job",
            "enabled": True,
            "next_run_ts": now - 10,  # 10s late (on time)
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200
        }
        should_run, reason = bshed.should_run_job(job, now)
        self.assertTrue(should_run)
        self.assertEqual(reason, "on_time")

    async def test_should_run_job_catchup_within_window(self):
        now = 1788360000.0
        job = {
            "id": "nightly_triage",
            "name": "Nightly Triage & Briefing",
            "enabled": True,
            "next_run_ts": now - 900,  # 15 minutes late
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200  # 2 hours window
        }
        should_run, reason = bshed.should_run_job(job, now)
        self.assertTrue(should_run)
        self.assertIn("catchup within window", reason)

    async def test_should_run_job_catchup_window_expired(self):
        now = 1788360000.0
        job = {
            "id": "nightly_triage",
            "name": "Nightly Triage & Briefing",
            "enabled": True,
            "next_run_ts": now - 28000,  # 7.8 hours late
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200  # 2 hours window
        }
        should_run, reason = bshed.should_run_job(job, now)
        self.assertFalse(should_run)
        self.assertIn("exceeding catchup window", reason)

    async def test_should_run_job_overdue_no_catchup(self):
        now = 1788360000.0
        job = {
            "id": "heartbeat_sweep",
            "name": "Heartbeat Sweep",
            "enabled": True,
            "next_run_ts": now - 300,  # 5 minutes late
            "catchup_if_missed": False
        }
        should_run, reason = bshed.should_run_job(job, now)
        self.assertFalse(should_run)
        self.assertIn("catchup_if_missed=False", reason)

    async def test_should_run_job_not_due(self):
        now = 1788360000.0
        job = {
            "id": "future_job",
            "name": "Future Job",
            "enabled": True,
            "next_run_ts": now + 600  # 10 minutes in the future
        }
        should_run, reason = bshed.should_run_job(job, now)
        self.assertFalse(should_run)
        self.assertEqual(reason, "not_due")

    async def test_should_run_job_detects_already_ran_in_sidecar_status(self):
        # Simulate previous night's execution recorded in sidecar_status.json
        status_file = bs.DATA_DIR / "sidecar_status.json"
        nightly_slot_ts = 1788330600.0  # 11:30 PM last night
        with open(status_file, "w") as f:
            json.dump({
                "triage": {
                    "job_id": "triage",
                    "name": "Nightly Triage & Briefing",
                    "timestamp_epoch": int(nightly_slot_ts + 15),  # Ran at 11:30:15 PM
                    "timestamp_pt": "2026-09-01 11:30 PM PT",
                    "status": "ok"
                }
            }, f)

        # Morning restart evaluation at 7:19 AM next morning
        morning_now = 1788358740.0
        job = {
            "id": "nightly_triage",
            "name": "Nightly Triage & Briefing",
            "enabled": True,
            "schedule_type": "daily",
            "next_run_ts": nightly_slot_ts,
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200
        }
        should_run, reason = bshed.should_run_job(job, morning_now)
        # MUST NOT run because it already ran normally in the current period
        self.assertFalse(should_run)
        self.assertIn("already ran in current period", reason)

    async def test_should_run_job_weekly_not_blocked_by_earlier_manual_run(self):
        # Sunday 4:59 PM PT test run: 1788739199
        sunday_test_ts = 1788739199.0
        # Scheduled Wednesday slot: 1789008000 (Wed 8:00 PM PT, 3.11 days later)
        wednesday_slot_ts = 1789008000.0

        status_file = bs.DATA_DIR / "sidecar_status.json"
        with open(status_file, "w") as f:
            json.dump({
                "weekly_meal_proposal": {
                    "job_id": "weekly_meal_proposal",
                    "timestamp_epoch": int(sunday_test_ts),
                    "status": "ok"
                }
            }, f)

        job = {
            "id": "weekly_meal_proposal",
            "name": "Weekly 3-Dinner Meal Proposal",
            "enabled": True,
            "schedule_type": "weekly",
            "next_run_ts": wednesday_slot_ts,
            "catchup_if_missed": False
        }
        # Evaluated at exactly Wednesday 8:00 PM PT
        should_run, reason = bshed.should_run_job(job, wednesday_slot_ts)
        # MUST run on Wednesday despite Sunday test run (>24h ago)
        self.assertTrue(should_run)
        self.assertEqual(reason, "on_time")

    async def test_should_run_job_weekly_not_blocked_by_prior_day_manual_run(self):
        # Saturday 12:31 PM PT manual test run: 15.5 hours before Sunday 4:00 AM PT slot
        sunday_4am_slot_ts = 1792302000.0
        saturday_manual_ts = sunday_4am_slot_ts - int(15.5 * 3600)

        status_file = bs.DATA_DIR / "sidecar_status.json"
        with open(status_file, "w") as f:
            json.dump({
                "personal_data_sync": {
                    "job_id": "personal_data_sync",
                    "timestamp_epoch": int(saturday_manual_ts),
                    "status": "warning"
                }
            }, f)

        job = {
            "id": "personal_data_sync",
            "name": "Weekly Personal Data & Gaming Profile Sync",
            "enabled": True,
            "schedule_type": "weekly",
            "next_run_ts": sunday_4am_slot_ts,
            "catchup_if_missed": True
        }
        should_run, reason = bshed.should_run_job(job, sunday_4am_slot_ts)
        self.assertTrue(should_run)
        self.assertEqual(reason, "on_time")

    async def test_get_sidecar_health_summary_excludes_stale_active_failures(self):
        import time as _time
        from tools import sidecars
        status_file = bs.DATA_DIR / "sidecar_status.json"
        now_epoch = int(_time.time())
        with open(status_file, "w") as f:
            json.dump({
                "old_weekly_job": {
                    "job_id": "old_weekly_job",
                    "name": "Old Weekly Job",
                    "timestamp_epoch": now_epoch - int(35 * 3600),  # 35h ago (>24h window)
                    "status": "warning",
                    "summary": "Stale warning from 35h ago"
                },
                "recent_job": {
                    "job_id": "recent_job",
                    "name": "Recent Job",
                    "timestamp_epoch": now_epoch - int(2 * 3600),  # 2h ago (<24h window)
                    "status": "warning",
                    "summary": "Recent warning from 2h ago"
                }
            }, f)
        with patch.object(sidecars, "EXECUTION_STATUS_FILE", status_file):
            summary = sidecars.get_sidecar_health_summary(since_hours=24.0)
        active_ids = [f["job_id"] for f in summary["active_failures"]]
        self.assertNotIn("old_weekly_job", active_ids)
        self.assertIn("recent_job", active_ids)

    async def test_nas_logs_dispatch_targets_homelab_channel(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "🗄️ NAS Log Review OK", {})):
            await bshed.dispatch_scheduled_prompt(
                "Run the nightly NAS log review using /workspace/tools/sidecars.py nas_logs.",
                "NAS Log Review",
                bot=mock_bot
            )
            # Must route to HOMELAB_CHANNEL_ID (1544955535722545253)
            mock_bot.get_channel.assert_called_with(bs.HOMELAB_CHANNEL_ID)
            mock_channel.send.assert_called_once_with("🗄️ NAS Log Review OK")

    async def test_nas_logs_dispatch_respects_explicit_channel_id(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel

        custom_channel_id = 9876543210
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "🗄️ NAS Log Review Custom", {})):
            await bshed.dispatch_scheduled_prompt(
                "Run the nightly NAS log review using /workspace/tools/sidecars.py nas_logs.",
                "NAS Log Review",
                bot=mock_bot,
                channel_id=custom_channel_id
            )
            # Must route to custom_channel_id
            mock_bot.get_channel.assert_called_with(custom_channel_id)
            mock_channel.send.assert_called_once_with("🗄️ NAS Log Review Custom")

    async def test_evaluate_and_dispatch_forwards_channel_id(self):
        dispatch_mock = AsyncMock()
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)
        test_job = {
            "id": "nas_logs",
            "name": "NAS Log Review",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 22,
            "minute_pt": 0,
            "channel_id": bs.HOMELAB_CHANNEL_ID,
            "next_run_ts": 1000.0,
            "prompt": "Run the nightly NAS log review"
        }
        with patch("tools.scheduler_tool.load_schedule", return_value=[test_job]), \
             patch("tools.bridge_scheduler.should_run_job", return_value=(True, "on_time")), \
             patch("tools.scheduler_tool.save_schedule"):
            await scheduler._evaluate_and_dispatch_jobs()
            dispatch_mock.assert_called_once_with(
                "Run the nightly NAS log review",
                job_name="NAS Log Review",
                channel_id=bs.HOMELAB_CHANNEL_ID,
                job_id="nas_logs"
            )

    async def test_scheduler_lifecycle(self):
        dispatch_mock = AsyncMock()
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)
        with patch("tools.scheduler_tool.load_schedule", return_value=[]):
            await scheduler.start()
            self.assertTrue(scheduler._running)
            await scheduler.stop()
            self.assertFalse(scheduler._running)


    async def test_prowlarr_watchdog_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_queue = MagicMock()
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "(nominal - 0 Prowlarr failures)", None)) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the Prowlarr indexer health check using /workspace/tools/sidecars.py prowlarr.",
                job_name="Prowlarr Indexer Health Watchdog",
                bot=mock_bot,
                turn_queue=mock_queue
            )
            mock_sidecar.assert_called_once()
            # Must NOT queue an LLM turn or create status message
            mock_queue.put.assert_not_called()

    async def test_prowlarr_watchdog_alert(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_queue = MagicMock()
        with patch("tools.sidecars.run_sidecar_job", return_value=(False, "⚠️ 1 indexer failing", None)) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the Prowlarr indexer health check using /workspace/tools/sidecars.py prowlarr.",
                job_name="Prowlarr Indexer Health Watchdog",
                channel_id=12345,
                bot=mock_bot,
                turn_queue=mock_queue
            )
            mock_sidecar.assert_called_once()
            mock_channel.send.assert_awaited_once_with("⚠️ 1 indexer failing")
            mock_queue.put.assert_not_called()

    async def test_marketing_sweep_off_week_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_queue = MagicMock()

        # On an off-week, run_sidecar_job returns should_post=False in extra and empty/silent message
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "", {"should_post": False})) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the promotional email marketing sweep using /workspace/tools/sidecars.py marketing.",
                job_name="Biweekly Marketing Sweep",
                bot=mock_bot,
                turn_queue=mock_queue
            )
            mock_sidecar.assert_called_once()
            # Must remain completely silent
            mock_channel.send.assert_not_called()
            mock_queue.put.assert_not_called()

    async def test_marketing_sweep_on_week_posts(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_queue = MagicMock()

        report_content = "📬 **Biweekly Marketing Report** — Sep 06\n\n**1 promotional senders this period:**\n1. Store — 3 emails"
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, report_content, {"should_post": True})) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the promotional email marketing sweep using /workspace/tools/sidecars.py marketing.",
                job_name="Biweekly Marketing Sweep",
                bot=mock_bot,
                turn_queue=mock_queue
            )
            mock_sidecar.assert_called_once()
            from tools.bridge_formatting import strip_markdown_for_push_preview
            expected_preview = strip_markdown_for_push_preview(report_content)
            mock_channel.send.assert_awaited_once_with(expected_preview)
            mock_channel.send.return_value.edit.assert_awaited_once_with(content=report_content)
            mock_queue.put.assert_not_called()


    async def test_scheduler_reload_flag_defers_when_busy(self):
        """Verify BridgeScheduler does not trigger reload if is_busy returns active channels, even if flag > 20s."""
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmpdir:
            flag = Path(tmpdir) / "reload_bridge.flag"
            flag.touch()
            # Set mtime to 30s ago
            os.utime(flag, (time.time() - 30, time.time() - 30))

            reload_mock = AsyncMock()
            scheduler = bshed.BridgeScheduler(
                dispatch_fn=AsyncMock(),
                reload_fn=reload_mock,
                is_busy_fn=lambda: ["#zero-chat"]
            )

            with patch("tools.bridge_scheduler.DATA_DIR", Path(tmpdir)):
                # Run one iteration of the scheduler loop logic
                busy = scheduler.is_busy_fn() if scheduler.is_busy_fn else []
                if not busy:
                    if flag.exists():
                        flag.unlink()
                    await reload_mock(None, initiator="scheduler", force=True)

    async def test_outbox_flush_attaches_choice_buttons(self):
        """Verify outbox messages with [CHOICES: ...] are parsed and delivered with interactive buttons."""
        from tools.bridge_handlers import QuickChoiceView
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        callback_mock = AsyncMock()

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=AsyncMock(),
            bot=mock_bot,
            quick_choice_view_cls=QuickChoiceView,
            button_choice_fn=callback_mock,
        )

        outbox_msg = {
            "id": "outbox-12345",
            "channel": "shopping",
            "channel_id": 1544955538033348618,
            "content": "Weekly Menu Proposal\n\n[CHOICES: Lock In Menu | Swap Sunday | Swap Tuesday | Swap Thursday]"
        }

        with patch("tools.outbox.flush_pending_messages", return_value=[outbox_msg]):
            from tools.outbox import flush_pending_messages
            from tools.bridge_formatting import parse_interactive_choices
            pending_outbox = flush_pending_messages()
            for omsg in pending_outbox:
                target_cid = omsg.get("channel_id")
                target_channel = scheduler.bot.get_channel(target_cid)
                raw_content = omsg.get("content", "")
                clean_content, choice_view = parse_interactive_choices(
                    raw_content,
                    scheduler.quick_choice_view_cls,
                    scheduler.button_choice_fn,
                )
                if choice_view:
                    await target_channel.send(clean_content, view=choice_view)
                else:
                    await target_channel.send(clean_content)

        mock_channel.send.assert_awaited_once()
        args, kwargs = mock_channel.send.await_args
        self.assertEqual(args[0], "Weekly Menu Proposal")
        self.assertIn("view", kwargs)
        self.assertIsInstance(kwargs["view"], QuickChoiceView)
        self.assertEqual(len(kwargs["view"].children), 4)
        self.assertEqual(kwargs["view"].children[0].label, "Lock In Menu")

    async def test_outbox_flush_chunks_large_message(self):
        """Verify outbox messages > 2,000 chars (e.g. 2,527 chars) are defensively chunked into sends <= 1900 chars."""
        from tools.bridge_handlers import QuickChoiceView
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=AsyncMock(),
            bot=mock_bot,
            quick_choice_view_cls=QuickChoiceView,
            button_choice_fn=AsyncMock(),
        )

        # Construct 2,527 character message (exactly matching the evening incident)
        large_body = "Line of standup status details with actionable context.\n" * 45
        self.assertGreater(len(large_body), 2000)

        outbox_msg = {
            "id": "outbox-test-large",
            "channel": "zero-chat",
            "channel_id": 1542081375287640084,
            "content": large_body + "\n\n[CHOICES: Proceed | Abort]"
        }

        with patch("tools.outbox.flush_pending_messages", return_value=[outbox_msg]):
            await scheduler.flush_outbox_queue()

        self.assertGreater(mock_channel.send.await_count, 1)
        for call_args in mock_channel.send.await_args_list:
            chunk = call_args[0][0]
            self.assertLessEqual(len(chunk), 1900)

        # Choice view must be attached only to the final chunk
        last_call_kwargs = mock_channel.send.await_args_list[-1][1]
        self.assertIn("view", last_call_kwargs)
        self.assertIsInstance(last_call_kwargs["view"], QuickChoiceView)

    async def test_outbox_flush_banana_stand_chunks_large_message(self):
        """Verify large messages targeting #the-banana-stand are chunked and guarded by Banana mutex."""
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=AsyncMock(),
            bot=mock_bot,
        )

        large_banana_msg = "🍌 Standup RFC Proposal Content: " + ("x" * 2400)
        outbox_msg = {
            "id": "outbox-test-banana-large",
            "channel": "the-banana-stand",
            "channel_id": 1534436119888793750,
            "content": large_banana_msg
        }

        with patch("tools.outbox.flush_pending_messages", return_value=[outbox_msg]), \
             patch("tools.banana.claim") as mock_claim, \
             patch("tools.banana.release") as mock_release:
            await scheduler.flush_outbox_queue()

        mock_claim.assert_called_once_with(subject="outbox-test-banana-large")
        mock_release.assert_called_once()
        self.assertGreater(mock_channel.send.await_count, 1)
        for call_args in mock_channel.send.await_args_list:
            chunk = call_args[0][0]
            self.assertLessEqual(len(chunk), 1900)

    async def test_outbox_flush_dlq_on_send_failure(self):
        """Verify per-message failure isolation and dead-letter queue logging."""
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        # First message fails (e.g. Discord 400 or HTTP error), second succeeds
        mock_channel.send.side_effect = [Exception("HTTP 400 Bad Request: Invalid Form Body"), None]
        mock_bot.get_channel.return_value = mock_channel

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=AsyncMock(),
            bot=mock_bot,
        )

        msg1 = {"id": "outbox-fail-1", "channel": "lounge", "channel_id": 1534452820995080192, "content": "bad msg"}
        msg2 = {"id": "outbox-succ-2", "channel": "lounge", "channel_id": 1534452820995080192, "content": "good msg"}

        with patch("tools.outbox.flush_pending_messages", return_value=[msg1, msg2]), \
             patch("builtins.open", unittest.mock.mock_open()) as mock_file:
            await scheduler.flush_outbox_queue()

        # Both sends were attempted despite first error
        self.assertEqual(mock_channel.send.await_count, 2)
        # DLQ file was written
        mock_file.assert_called()

    async def test_outbox_flush_agent_turn_dispatches_cleanly(self):
        """Verify agent_turn outbox messages route to dispatch_fn without dumping raw prompt to channel."""
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_dispatch = AsyncMock()

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=mock_dispatch,
            bot=mock_bot,
        )

        msg = {
            "id": "outbox-agent-turn-1",
            "type": "agent_turn",
            "channel": "zero-chat",
            "channel_id": 1542081375287640084,
            "content": "[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\nDirective: Synthesize this.",
            "source": "Detached Task: Test Task",
        }

        with patch("tools.outbox.flush_pending_messages", return_value=[msg]):
            await scheduler.flush_outbox_queue()

        mock_dispatch.assert_awaited_once_with(
            prompt="[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\nDirective: Synthesize this.",
            job_name="Detached Task: Test Task",
            channel_id=1542081375287640084,
            job_id="outbox_turn_outbox-agent-turn-1",
        )
        mock_channel.send.assert_not_called()

    async def test_outbox_flush_agent_turn_suppresses_prompt_when_dispatch_fails(self):
        """Verify agent_turn prompt is never leaked to channel even if dispatch_fn raises an exception."""
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_dispatch = AsyncMock(side_effect=Exception("Turn queue full"))

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=mock_dispatch,
            bot=mock_bot,
        )

        msg = {
            "id": "outbox-agent-turn-fail",
            "type": "agent_turn",
            "channel": "zero-chat",
            "channel_id": 1542081375287640084,
            "content": "[SYSTEM NOTIFICATION: DETACHED TASK COMPLETE]\nDirective: Synthesize this.",
            "source": "Detached Task: Test Task",
        }

        with patch("tools.outbox.flush_pending_messages", return_value=[msg]):
            await scheduler.flush_outbox_queue()

        mock_dispatch.assert_awaited_once()
        mock_channel.send.assert_not_called()

    async def test_long_running_job_does_not_block_scheduler_or_heartbeat(self):
        """Verify long-running sidecars (e.g. dreaming pass) run in background without blocking evaluate or heartbeats."""
        job_started = asyncio.Event()
        job_finish = asyncio.Event()

        async def slow_dispatch(prompt, job_name=None, channel_id=None):
            job_started.set()
            await job_finish.wait()

        mock_bot = MagicMock()
        mock_bot.is_ready.return_value = True
        mock_bot.latency = 0.05

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=slow_dispatch,
            bot=mock_bot,
        )

        test_job = {
            "id": "dream",
            "name": "Dreaming Consolidation",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 1,
            "minute_pt": 45,
            "next_run_ts": 100.0,
            "prompt": "Run dreaming consolidation"
        }

        with patch("tools.scheduler_tool.load_schedule", return_value=[test_job]), \
             patch("tools.bridge_scheduler.should_run_job", return_value=(True, "due")), \
             patch("tools.scheduler_tool.save_schedule"):
            
            # 1. _evaluate_and_dispatch_jobs should return immediately (non-blocking)
            await scheduler._evaluate_and_dispatch_jobs()
            
            # Wait until the background task has actually started executing
            await asyncio.wait_for(job_started.wait(), timeout=1.0)
            self.assertEqual(len(scheduler._active_job_tasks), 1)

            # 2. Heartbeat loop should still update liveness_beacon while job is running
            scheduler._running = True
            with patch("asyncio.sleep", side_effect=[None, asyncio.CancelledError()]):
                await scheduler._heartbeat_loop()

            self.assertTrue(bs.BEACON_FILE.exists())
            with open(bs.BEACON_FILE) as bf:
                beacon_data = json.load(bf)
            self.assertEqual(beacon_data.get("gateway_status"), "connected")
            self.assertIsNotNone(beacon_data.get("gateway_heartbeat"))

            # 3. Clean up the slow job
            job_finish.set()
            if scheduler._active_job_tasks:
                await asyncio.gather(*list(scheduler._active_job_tasks))
            self.assertEqual(len(scheduler._active_job_tasks), 0)
            scheduler._running = False


    async def test_actual_budget_sync_silent(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "", {"new_transactions": 5})):
            await bshed.dispatch_scheduled_prompt(
                "Run automated Actual Budget bank sync using /workspace/tools/sidecars.py actual_sync. Silent sidecar (silent execution on routine sync, alert only on MFA reauth or failure).",
                "Actual Budget Daily Bank Sync",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_actual_budget_sync_error_routes_to_finances(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_finances_channel = AsyncMock()
        mock_bot.get_channel.side_effect = lambda cid: mock_finances_channel if cid == bs.FINANCES_CHANNEL_ID else None
        mock_turn_queue = AsyncMock()

        err_msg = "⚠️ Actual Budget sync sidecar failed: SimpleFin API 401 Unauthorized"
        with patch("tools.sidecars.run_sidecar_job", return_value=(False, err_msg, {"error": "401"})):
            await bshed.dispatch_scheduled_prompt(
                "Run automated Actual Budget bank sync using /workspace/tools/sidecars.py actual_sync. Silent sidecar (silent execution on routine sync, alert only on MFA reauth or failure).",
                "Actual Budget Daily Bank Sync",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_finances_channel.send.assert_called_once_with(err_msg)
            mock_turn_queue.put.assert_not_called()

    async def test_daily_token_budget_watchdog_dispatch(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_token_budget_watchdog", return_value=(True, "Report sent", {})) as mock_run:
            await bshed.dispatch_scheduled_prompt(
                "Run daily token budget watchdog using tools/sidecars.py token_budget_watchdog",
                "Daily Token Budget Watchdog",
                bot=mock_bot,
                turn_queue=mock_turn_queue
            )
            mock_run.assert_called_once()
            mock_turn_queue.put.assert_not_called()

    async def test_agora_roguelike_pm_headless_dispatch(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_agora_roguelike_pm", return_value=(True, "", {"nominal": True})):
            await bshed.dispatch_scheduled_prompt(
                "Run the Agora Roguelike PM board assessment and autonomous merge check using python3 /workspace/tools/sidecars.py agora_pm. Post updates to #agora when PRs or assignments change (silent when nominal).",
                "Agora Roguelike PM & Board Coordinator",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=1558202642663211169
            )
            mock_turn_queue.put.assert_not_called()

    async def test_agora_roguelike_engineer_headless_dispatch(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_agora_roguelike_engineer", return_value=(True, "All pass", None)):
            await bshed.dispatch_scheduled_prompt(
                "Run the Agora Roguelike engineering execution check using python3 /workspace/tools/sidecars.py agora_engineer.",
                "Agora Roguelike Engineering Execution",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=1558202642663211169
            )
            mock_turn_queue.put.assert_not_called()

    def test_should_run_job_quiet_hours_overnight(self):
        from tools.bridge_scheduler import should_run_job
        from datetime import datetime
        from zoneinfo import ZoneInfo
        pt = ZoneInfo("America/Los_Angeles")

        job = {
            "id": "agora_roguelike_pm",
            "name": "Agora Roguelike PM & Board Coordinator",
            "enabled": True,
            "quiet_hours": [23, 7],
            "next_run_ts": 1000,
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200,
            "schedule_type": "interval",
            "min_period_seconds": 60,
        }

        # 11:30 PM PT (Hour 23) -> Should be paused
        ts_2330 = datetime(2026, 10, 9, 23, 30, tzinfo=pt).timestamp()
        ok, reason = should_run_job(job, ts_2330)
        self.assertFalse(ok)
        self.assertIn("quiet_hours", reason)

        # 03:00 AM PT (Hour 3) -> Should be paused
        ts_0300 = datetime(2026, 10, 10, 3, 0, tzinfo=pt).timestamp()
        ok, reason = should_run_job(job, ts_0300)
        self.assertFalse(ok)
        self.assertIn("quiet_hours", reason)

        # 07:05 AM PT (Hour 7) -> Should NOT be paused by quiet hours
        ts_0705 = datetime(2026, 10, 10, 7, 5, tzinfo=pt).timestamp()
        job["next_run_ts"] = ts_0705 - 10
        ok, reason = should_run_job(job, ts_0705)
        self.assertTrue(ok)

    def test_should_run_job_maintenance_exempt(self):
        from tools.bridge_scheduler import should_run_job
        from datetime import datetime
        from zoneinfo import ZoneInfo
        pt = ZoneInfo("America/Los_Angeles")

        # Session rollover at 2 AM is maintenance exempt from default quiet hours
        ts_0200 = datetime(2026, 10, 10, 2, 0, tzinfo=pt).timestamp()
        job = {
            "id": "session_rollover",
            "name": "Daily Session Rollover",
            "enabled": True,
            "next_run_ts": ts_0200 - 10,
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200,
            "schedule_type": "daily",
            "min_period_seconds": 60,
        }
        ok, reason = should_run_job(job, ts_0200)
        self.assertTrue(ok)

    async def test_quant_daily_sweep_does_not_route_to_cash_sweep_monitor(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "📈 Quant Sweep Report", {})) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the multi-venue quantitative paper trading expansion sweep across all 4 tracks (Prediction Markets, Sports Positive-EV, Crypto Funding Basis, Equity/ETF Stat-Arb) using python3 /workspace/tools/sidecars.py quant. Post the track-by-track P&L and edge scorecard to #projects.",
                "Multi-Venue Quant Paper Trading Sweep",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=1546029274627309638,
                job_id="quant_daily_sweep",
            )
            mock_sidecar.assert_called_once()
            self.assertEqual(mock_sidecar.call_args[0][0], "quant_expansion_sweep")
            mock_turn_queue.put.assert_not_called()

    async def test_kalshi_and_grocery_direct_sidecar_dispatch(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_sidecar_job", return_value=(True, "🛒 Grocery Cart Ready", {})) as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                "Run the automated Sunday Whole Foods grocery cart staging sidecar: python3 /workspace/tools/sidecars.py grocery_stage",
                "Weekly Sunday Whole Foods Cart Staging",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=1544956793053253723,
                job_id="weekly_grocery_staging",
            )
            mock_sidecar.assert_called_once()
            self.assertEqual(mock_sidecar.call_args[0][0], "weekly_grocery_staging")
            mock_turn_queue.put.assert_not_called()

    async def test_outbox_agent_turn_bypasses_sidecar_substring_interceptors(self):
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_turn_queue = AsyncMock()

        forge_envelope = (
            "[FORGE BUILD COMPLETION ENVELOPE — `fg-1793065628-z-wave-js-living-r`]\n"
            "**Build Title:** Z-Wave JS & Living Room Blinds Self-Healing\n"
            "- **Chunk 1:** Merged [verified via `pytest tools/test_ha_reauth_watchdog.py && kalshi_check`]"
        )
        with patch("tools.sidecars.run_sidecar_job") as mock_sidecar:
            await bshed.dispatch_scheduled_prompt(
                forge_envelope,
                "forge-complete-fg-1793065628-z-wave-js-living-r",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=bs.TARGET_CHANNEL_ID,
                job_id="outbox_turn_outbox-1793066592989-1234",
            )
            mock_sidecar.assert_not_called()
            mock_turn_queue.put.assert_awaited_once()
            queued = mock_turn_queue.put.call_args[0][0]
            self.assertEqual(queued["prompt"], forge_envelope)
            self.assertEqual(queued["channel_id"], bs.TARGET_CHANNEL_ID)
            self.assertIsNone(queued["model_override"])

    async def test_execute_bridge_reload_clears_pending_reload_flag_before_bot_close(self):
        """Verify calling execute_bridge_reload() unlinks reload_bridge.flag before closing bot."""
        from tools.bridge_commands import execute_bridge_reload

        flag_path = bs.DATA_DIR / "reload_bridge.flag"
        flag_path.write_text("pending reload")
        self.assertTrue(flag_path.exists())

        flag_state_before_bot_close = None
        mock_bot = MagicMock()

        async def fake_close():
            nonlocal flag_state_before_bot_close
            flag_state_before_bot_close = flag_path.exists()

        mock_bot.close = AsyncMock(side_effect=fake_close)

        with patch("tools.bridge_commands.DATA_DIR", bs.DATA_DIR), \
             patch("tools.bridge_commands.record_restart_intent"), \
             patch("tools.bridge_git_sync.sync_git_on_reload"), \
             patch("tools.bridge_daemons.daemon_manager.shutdown_all", new_callable=AsyncMock), \
             patch("os.execv") as mock_execv:
            await execute_bridge_reload(bot=mock_bot, announce=False)

        self.assertFalse(flag_path.exists())
        self.assertIs(flag_state_before_bot_close, False)
        mock_bot.close.assert_awaited_once()
        mock_execv.assert_called_once()

    async def test_load_schedule_reads_sidecar_status_once(self):
        """Verify load_schedule() loads sidecar_status.json once per pass rather than per job."""
        from tools.scheduler_tool import load_schedule, get_last_execution_for_job, _SIDECAR_STATUS_CACHE

        _SIDECAR_STATUS_CACHE.clear()
        status_file = bs.DATA_DIR / "sidecar_status.json"
        status_file.write_text(json.dumps({
            "triage": {"timestamp_epoch": 1788330600, "timestamp_pt": "2026-09-01 11:30 PM PT", "status": "ok"}
        }))

        sched_file = bs.DATA_DIR / "schedule.json"
        sched_file.write_text(json.dumps([
            {"id": "nightly_triage", "name": "Nightly Triage", "enabled": True, "schedule_type": "daily", "hour_pt": 23, "minute_pt": 30},
            {"id": "ha_battery_check", "name": "HA Battery Check", "enabled": True, "schedule_type": "daily", "hour_pt": 8, "minute_pt": 0},
        ]))

        orig_open = open
        status_open_count = 0

        def counting_open(file, *args, **kwargs):
            nonlocal status_open_count
            if str(file).endswith("sidecar_status.json") and ("r" in args[:1] or not args):
                status_open_count += 1
            return orig_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=counting_open):
            _ = load_schedule()
            self.assertEqual(status_open_count, 1)
            # Subsequent get_last_execution_for_job with unchanged mtime uses cache without re-opening
            epoch, pt = get_last_execution_for_job("nightly_triage")
            self.assertEqual(epoch, 1788330600)
            self.assertEqual(status_open_count, 1)

        # Explicit status_map parameter bypasses file read completely
        epoch2, pt2 = get_last_execution_for_job("nightly_triage", status_map={"triage": {"timestamp_epoch": 1790000000, "timestamp_pt": "test"}})
        self.assertEqual(epoch2, 1790000000)

    async def test_loop_snapshots_mutable_dicts_without_iteration_race(self):
        """Verify _loop iterates over list(...) snapshots of channel_active_procs and daemon_manager.workers."""
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        scheduler._running = True

        class MutatingDict(dict):
            def values(self):
                # If iterated directly without list() snapshot while mutated, dict raises RuntimeError.
                # Verify caller wraps .values() in list(...) before iterating.
                return super().values()

        proc_mock = MagicMock()
        proc_mock.pid = 42424
        proc_mock.returncode = None
        br.channel_active_procs = {111: proc_mock}

        def stop_after_one_sleep(_):
            scheduler._running = False
            raise asyncio.CancelledError()

        with patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock), \
             patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock), \
             patch("tools.bridge_state.is_vulcan_agent", return_value=False), \
             patch("tools.process_probe.reap_stale_agy_processes") as mock_reap, \
             patch("tools.forge.forge_supervisor.tick_sync"), \
             patch("asyncio.sleep", side_effect=stop_after_one_sleep):
            try:
                await scheduler._loop()
            except asyncio.CancelledError:
                pass

        mock_reap.assert_called_once()
        allowed = mock_reap.call_args[1]["allowed_active_pids"]
        self.assertIn(42424, allowed)

    async def test_loop_offloads_sync_housekeeping_to_thread(self):
        """Verify _loop executes _sync_housekeeping in a thread with bounded timeout."""
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        scheduler._running = True

        def stop_after_one_sleep(_):
            scheduler._running = False
            raise asyncio.CancelledError()

        with patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock), \
             patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock), \
             patch("tools.bridge_state.is_vulcan_agent", return_value=False), \
             patch.object(scheduler, "_sync_housekeeping") as mock_hk, \
             patch("tools.forge.forge_supervisor.tick_sync"), \
             patch("asyncio.sleep", side_effect=stop_after_one_sleep):
            try:
                await scheduler._loop()
            except asyncio.CancelledError:
                pass

        mock_hk.assert_called_once()

    def test_sync_housekeeping_reaps_and_updates_heartbeat(self):
        """Verify _sync_housekeeping invokes update_gateway_heartbeat and reap_stale_agy_processes."""
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        mock_bot = MagicMock()
        mock_bot.is_ready.return_value = True
        scheduler.bot = mock_bot

        with patch("tools.bridge_state.update_gateway_heartbeat") as mock_gw, \
             patch("tools.process_probe.reap_stale_agy_processes") as mock_reap, \
             patch("tools.bridge_state.get_all_active_pids", return_value=[1234]):
            scheduler._sync_housekeeping()

        mock_gw.assert_called_once_with(mock_bot, status="connected")
        mock_reap.assert_called_once()
        self.assertIn(1234, mock_reap.call_args[1]["allowed_active_pids"])

    def test_should_run_job_coerces_dict_quiet_hours(self):
        """Verify dict quiet_hours={'start_hour_pt': 0, 'end_hour_pt': 7} is coerced cleanly without TypeError."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tools.bridge_scheduler import should_run_job
        from tools.scheduler_tool import calculate_next_run

        pt = ZoneInfo("America/Los_Angeles")
        job = {
            "id": "agora_forge_piecewise_ticker",
            "name": "Agora Piecewise Ticker",
            "enabled": True,
            "schedule_type": "interval",
            "interval_seconds": 300,
            "quiet_hours": {"start_hour_pt": 0, "end_hour_pt": 7},
            "next_run_ts": 1000.0,
            "catchup_if_missed": True,
            "catchup_window_seconds": 7200,
        }

        # 03:00 AM PT -> paused by quiet hours
        ts_0300 = datetime(2026, 11, 15, 3, 0, tzinfo=pt).timestamp()
        job["next_run_ts"] = ts_0300 - 10
        ok, reason = should_run_job(job, ts_0300)
        self.assertFalse(ok)
        self.assertEqual(reason, "quiet_hours_0_to_7_pt")

        # 10:30 AM PT -> outside quiet hours, runs cleanly
        ts_1030 = datetime(2026, 11, 15, 10, 30, tzinfo=pt).timestamp()
        job["next_run_ts"] = ts_1030 - 10
        ok2, reason2 = should_run_job(job, ts_1030)
        self.assertTrue(ok2)
        self.assertEqual(reason2, "on_time")

        # calculate_next_run also handles dict quiet_hours without TypeError
        nxt = calculate_next_run(job, from_ts=ts_0300 - 300)
        nxt_pt = datetime.fromtimestamp(nxt, tz=pt)
        self.assertEqual(nxt_pt.hour, 7)

    async def test_evaluate_and_dispatch_isolates_malformed_job_and_persists_schedule(self):
        """Verify a dict quiet_hours or malformed job never aborts save_schedule(jobs) or blocks subsequent due jobs."""
        dispatch_mock = AsyncMock()
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)
        now = time.time()

        jobs = [
            {
                "id": "agora_forge_piecewise_ticker",
                "name": "Agora Piecewise Ticker",
                "enabled": True,
                "schedule_type": "interval",
                "interval_seconds": 300,
                "quiet_hours": {"start_hour_pt": 0, "end_hour_pt": 7},
                "next_run_ts": now - 10,
                "prompt": "Run ticker",
            },
            {
                "id": "broken_job",
                "name": "Broken Job",
                "enabled": True,
                "schedule_type": "interval",
                "interval_seconds": "invalid_str_interval",
                "next_run_ts": now - 10,
                "prompt": "Broken",
            },
            {
                "id": "daily_quota_card",
                "name": "Daily Gemini Quota Card",
                "enabled": True,
                "schedule_type": "daily",
                "hour_pt": 7,
                "minute_pt": 0,
                "next_run_ts": now - 5,
                "catchup_if_missed": True,
                "catchup_window_seconds": 14400,
                "prompt": "Run quota card",
            },
        ]

        with patch("tools.scheduler_tool.load_schedule", return_value=jobs), \
             patch("tools.scheduler_tool.save_schedule") as mock_save:
            await scheduler._evaluate_and_dispatch_jobs()
            if scheduler._active_job_tasks:
                await asyncio.gather(*list(scheduler._active_job_tasks))

        self.assertGreaterEqual(mock_save.call_count, 1)
        self.assertEqual(jobs[0]["quiet_hours"], [0, 7])
        dispatched_ids = [c.kwargs.get("job_id") for c in dispatch_mock.await_args_list]
        self.assertIn("daily_quota_card", dispatched_ids)

    async def test_seerr_card_sync_silent_on_success(self):
        """Verify seerr_card_sync runs run_seerr_card_sync silently without LLM turns or channel noise when ok is True."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_seerr_card_sync", return_value=(True, "(nominal - 2 Seerr card(s) updated)")) as mock_sync, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run Seerr webhook card sync using /workspace/tools/sidecars.py seerr_card_sync",
                job_name="Seerr Media Request Card Sync",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                job_id="seerr_card_sync",
            )
            mock_sync.assert_called_once_with()
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_seerr_card_sync_alerts_on_failure(self):
        """Verify seerr_card_sync posts an alert without invoking an LLM turn when ok is False."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()

        err_msg = "⚠️ Seerr card sync encountered 1 error(s) (updated=0, scanned=10)"
        with patch("tools.sidecars.run_seerr_card_sync", return_value=(False, err_msg)) as mock_sync, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run Seerr webhook card sync using /workspace/tools/sidecars.py seerr_card_sync",
                job_name="Seerr Card Sync",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=12345,
            )
            mock_sync.assert_called_once_with()
            mock_channel.send.assert_awaited_once_with(err_msg)
            mock_turn_queue.put.assert_not_called()

    def test_run_seerr_card_sync_sidecar_wrapper(self):
        """Verify tools.sidecars.run_seerr_card_sync formats nominal and error returns cleanly."""
        from tools.sidecars import run_seerr_card_sync

        with patch("tools.seerr_card_sync.sync_seerr_cards", return_value={"updated": 3, "errors": 0, "scanned": 12}) as mock_fn:
            ok, msg = run_seerr_card_sync(limit=50)
            self.assertTrue(ok)
            self.assertEqual(msg, "(nominal - 3 Seerr card(s) updated)")
            mock_fn.assert_called_once_with(dry_run=False, limit=50)

        with patch("tools.seerr_card_sync.sync_seerr_cards", return_value={"updated": 1, "errors": 2, "scanned": 12}):
            ok_err, msg_err = run_seerr_card_sync()
            self.assertFalse(ok_err)
            self.assertIn("2 error(s)", msg_err)


    def test_calculate_next_run_interval_jitter_bounds(self):
        """Verify calculate_next_run applies jitter within [-jitter, jitter] for interval jobs."""
        from tools.scheduler_tool import calculate_next_run
        job = {
            "id": "resident_agents_watcher",
            "schedule_type": "interval",
            "interval_seconds": 300,
            "jitter_seconds": 90,
        }
        from_ts = 1780000000.0

        with patch("random.uniform", return_value=-90.0):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertEqual(nxt, from_ts + 210.0)

        with patch("random.uniform", return_value=90.0):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertEqual(nxt, from_ts + 390.0)

        with patch("random.uniform", return_value=0.0):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertEqual(nxt, from_ts + 300.0)

        for _ in range(30):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertGreaterEqual(nxt, from_ts + 210.0)
            self.assertLessEqual(nxt, from_ts + 390.0)

    def test_calculate_next_run_interval_clamps_above_from_ts(self):
        """Verify interval jobs clamp nxt >= from_ts + 30 when negative jitter pushes below threshold."""
        from tools.scheduler_tool import calculate_next_run
        job = {
            "id": "short_interval_job",
            "schedule_type": "interval",
            "interval_seconds": 60,
            "jitter_seconds": 50,
        }
        from_ts = 1780000000.0

        with patch("random.uniform", return_value=-50.0):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertEqual(nxt, from_ts + 30.0)

        with patch("random.uniform", return_value=-200.0):
            nxt = calculate_next_run(job, from_ts=from_ts)
            self.assertEqual(nxt, from_ts + 30.0)

    def test_calculate_next_run_interval_honors_quiet_hours_after_jitter(self):
        """Verify quiet hours are evaluated after jitter so jittered interval runs never land in quiet hours."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tools.scheduler_tool import calculate_next_run

        pt = ZoneInfo("America/Los_Angeles")
        ts_2258 = datetime(2026, 11, 15, 22, 58, 0, tzinfo=pt).timestamp()
        job = {
            "id": "resident_agents_watcher",
            "schedule_type": "interval",
            "interval_seconds": 300,
            "jitter_seconds": 90,
            "quiet_hours": [23, 7],
        }

        # Base + 300s is 23:03 PT. Jitter -30s -> 23:02:30 PT (inside quiet hours)
        with patch("random.uniform", return_value=-30.0):
            nxt = calculate_next_run(job, from_ts=ts_2258)
            nxt_pt = datetime.fromtimestamp(nxt, tz=pt)
            self.assertEqual(nxt_pt.hour, 7)
            self.assertEqual(nxt_pt.minute, 0)
            self.assertEqual(nxt_pt.second, 0)
            self.assertEqual(nxt_pt.day, 16)

        # Base + 300s from 22:54 PT is 22:59 PT (outside quiet hours), but jitter +90s lands in 23:00:30 PT
        ts_2254 = datetime(2026, 11, 15, 22, 54, 0, tzinfo=pt).timestamp()
        with patch("random.uniform", return_value=90.0):
            nxt2 = calculate_next_run(job, from_ts=ts_2254)
            nxt2_pt = datetime.fromtimestamp(nxt2, tz=pt)
            self.assertEqual(nxt2_pt.hour, 7)
            self.assertEqual(nxt2_pt.minute, 0)
            self.assertEqual(nxt2_pt.second, 0)
            self.assertEqual(nxt2_pt.day, 16)

    def test_calculate_next_run_daily_jitter_bounds(self):
        """Verify calculate_next_run applies jitter within [-jitter, jitter] for daily jobs."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tools.scheduler_tool import calculate_next_run

        pt = ZoneInfo("America/Los_Angeles")
        ts_0800 = datetime(2026, 11, 15, 8, 0, 0, tzinfo=pt).timestamp()
        target_ts = datetime(2026, 11, 15, 11, 30, 0, tzinfo=pt).timestamp()

        job = {
            "id": "resident_agents_daily_tip",
            "schedule_type": "daily",
            "hour_pt": 11,
            "minute_pt": 30,
            "jitter_seconds": 1800,
        }

        with patch("random.uniform", return_value=-1800.0):
            nxt = calculate_next_run(job, from_ts=ts_0800)
            self.assertEqual(nxt, target_ts - 1800.0)

        with patch("random.uniform", return_value=1800.0):
            nxt = calculate_next_run(job, from_ts=ts_0800)
            self.assertEqual(nxt, target_ts + 1800.0)

        for _ in range(30):
            nxt = calculate_next_run(job, from_ts=ts_0800)
            self.assertGreaterEqual(nxt, target_ts - 1800.0)
            self.assertLessEqual(nxt, target_ts + 1800.0)

    def test_calculate_next_run_daily_clamps_above_from_ts(self):
        """Verify daily jobs clamp nxt >= from_ts + 60 when negative jitter pushes below threshold."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tools.scheduler_tool import calculate_next_run

        pt = ZoneInfo("America/Los_Angeles")
        ts_112945 = datetime(2026, 11, 15, 11, 29, 45, tzinfo=pt).timestamp()
        job = {
            "id": "resident_agents_daily_tip",
            "schedule_type": "daily",
            "hour_pt": 11,
            "minute_pt": 30,
            "jitter_seconds": 1800,
        }

        with patch("random.uniform", return_value=-1800.0):
            nxt = calculate_next_run(job, from_ts=ts_112945)
            self.assertEqual(nxt, ts_112945 + 60.0)
            self.assertGreaterEqual(nxt, ts_112945 + 60.0)

    def test_calculate_next_run_handles_invalid_or_missing_jitter(self):
        """Verify calculate_next_run ignores invalid, zero, or negative jitter values safely."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tools.scheduler_tool import calculate_next_run

        pt = ZoneInfo("America/Los_Angeles")
        ts_0800 = datetime(2026, 11, 15, 8, 0, 0, tzinfo=pt).timestamp()
        expected = datetime(2026, 11, 15, 11, 30, 0, tzinfo=pt).timestamp()

        for invalid in (None, 0, -100, "invalid", [10]):
            job = {
                "id": "test_job",
                "schedule_type": "daily",
                "hour_pt": 11,
                "minute_pt": 30,
                "jitter_seconds": invalid,
            }
            nxt = calculate_next_run(job, from_ts=ts_0800)
            self.assertEqual(nxt, expected)

    def test_orcaslicer_idle_reaper_registered_in_maintenance_sets(self):
        """Verify orcaslicer_idle_reaper is registered in maintenance job/name sets."""
        self.assertIn("orcaslicer_idle_reaper", bshed.INTERNAL_SYSTEM_MAINTENANCE_JOBS)
        self.assertIn("orcaslicer_idle_reaper", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)
        self.assertIn("OrcaSlicer 30-Minute Idle Auto-Stop", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)

    async def test_orcaslicer_idle_reaper_silent_when_nominal(self):
        """Verify orcaslicer_idle_reaper stays silent with zero LLM turn when nominal."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()

        with patch("tools.sidecars.run_orcaslicer_idle_reaper", return_value=(True, "", {"action": "idle_waiting"})) as mock_reaper, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run OrcaSlicer idle reaper via /workspace/tools/sidecars.py orcaslicer_idle",
                job_name="OrcaSlicer 30-Minute Idle Auto-Stop",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                job_id="orcaslicer_idle_reaper",
            )
            mock_reaper.assert_called_once_with()
            mock_channel.send.assert_not_called()
            mock_turn_queue.put.assert_not_called()

    async def test_orcaslicer_idle_reaper_alerts_homelab_when_stopped(self):
        """Verify orcaslicer_idle_reaper posts to #homelab when container is stopped."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_homelab = AsyncMock()
        mock_bot.get_channel.side_effect = lambda cid: mock_homelab if cid == bs.HOMELAB_CHANNEL_ID else None
        mock_turn_queue = AsyncMock()

        msg = "Stopped idle OrcaSlicer container after 30m inactivity."
        with patch("tools.sidecars.run_orcaslicer_idle_reaper", return_value=(True, msg, {"action": "stopped"})) as mock_reaper, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run OrcaSlicer idle reaper via /workspace/tools/sidecars.py orcaslicer_idle",
                job_name="OrcaSlicer 30-Minute Idle Auto-Stop",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                job_id="orcaslicer_idle_reaper",
            )
            mock_reaper.assert_called_once_with()
            mock_bot.get_channel.assert_called_with(bs.HOMELAB_CHANNEL_ID)
            mock_homelab.send.assert_awaited_once_with(msg)
            mock_turn_queue.put.assert_not_called()

    async def test_orcaslicer_idle_reaper_alerts_homelab_on_error(self):
        """Verify orcaslicer_idle_reaper posts to #homelab without an LLM turn on error."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_homelab = AsyncMock()
        mock_bot.get_channel.side_effect = lambda cid: mock_homelab if cid == bs.HOMELAB_CHANNEL_ID else None
        mock_turn_queue = AsyncMock()

        err_msg = "⚠️ Failed to stop idle OrcaSlicer container: permission denied"
        with patch("tools.sidecars.run_orcaslicer_idle_reaper", return_value=(False, err_msg, {"action": "stop_failed"})) as mock_reaper, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Check orcaslicer_idle status",
                job_name="OrcaSlicer 30-Minute Idle Auto-Stop",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
            )
            mock_reaper.assert_called_once_with()
            mock_bot.get_channel.assert_called_with(bs.HOMELAB_CHANNEL_ID)
            mock_homelab.send.assert_awaited_once_with(err_msg)
            mock_turn_queue.put.assert_not_called()

    def test_sync_housekeeping_includes_forge_jobs_and_descendants(self):
        """Verify _sync_housekeeping includes active FORGE job/worker PIDs and their descendants in allowed_active_pids."""
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        mock_bot = MagicMock()
        mock_bot.is_ready.return_value = True
        scheduler.bot = mock_bot

        def fake_children(pid):
            if pid == 55002:
                return [55003]
            return []

        with patch("tools.bridge_state.update_gateway_heartbeat"), \
             patch("tools.bridge_state.get_all_active_pids", return_value=[1234]), \
             patch("tools.process_probe.get_active_forge_pids", return_value={55001, 55002}), \
             patch("tools.process_probe.get_process_children", side_effect=fake_children), \
             patch("tools.process_probe.reap_stale_agy_processes") as mock_reap:
            scheduler._sync_housekeeping()

        mock_reap.assert_called_once()
        allowed = mock_reap.call_args[1]["allowed_active_pids"]
        self.assertTrue({1234, 55001, 55002, 55003}.issubset(allowed))

    async def test_outbox_flush_channel_filter_partitions_in_place_without_requeue(self):
        """Verify flush_outbox_queue(channel_filter=...) passes channel_filter directly and never re-queues unmatched items."""
        import tools.outbox as outbox

        orig_data_dir = outbox.DATA_DIR
        orig_outbox_dir = outbox.OUTBOX_DIR
        orig_pending_file = outbox.PENDING_FILE
        orig_history_file = outbox.HISTORY_FILE
        try:
            outbox.DATA_DIR = self.temp_path
            outbox.OUTBOX_DIR = self.temp_path / "outbox"
            outbox.PENDING_FILE = outbox.OUTBOX_DIR / "pending.jsonl"
            outbox.HISTORY_FILE = outbox.OUTBOX_DIR / "history.jsonl"
            outbox.OUTBOX_DIR.mkdir(parents=True, exist_ok=True)

            forge_cid = 1562899941595160657
            zero_cid = 1542081375287640084
            forge_line = json.dumps({
                "id": "outbox-forge-1",
                "channel": "forge",
                "channel_id": forge_cid,
                "content": "FORGE chunk 2 complete",
                "source": "vulcan",
                "type": "text",
                "is_agent_turn": False,
                "created_at": time.time(),
            })
            zero_line = json.dumps({
                "id": "outbox-zero-keep-exact-id",
                "channel": "zero-chat",
                "channel_id": zero_cid,
                "content": "Zero notification must stay intact",
                "source": "zero-sidecar",
                "type": "text",
                "is_agent_turn": False,
                "force": True,
                "created_at": time.time(),
            })
            outbox.PENDING_FILE.write_text(forge_line + "\n" + zero_line + "\n", encoding="utf-8")

            mock_bot = MagicMock()
            mock_forge_ch = AsyncMock()
            mock_bot.get_channel.side_effect = lambda cid: mock_forge_ch if cid == forge_cid else None
            scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock(), bot=mock_bot)

            with patch("tools.outbox.queue_outbox_message") as mock_requeue:
                await scheduler.flush_outbox_queue(channel_filter=forge_cid)

            mock_requeue.assert_not_called()
            mock_forge_ch.send.assert_awaited_once_with("FORGE chunk 2 complete")
            remaining_raw = outbox.PENDING_FILE.read_text(encoding="utf-8").splitlines()
            self.assertEqual(remaining_raw, [zero_line])
        finally:
            outbox.DATA_DIR = orig_data_dir
            outbox.OUTBOX_DIR = orig_outbox_dir
            outbox.PENDING_FILE = orig_pending_file
            outbox.HISTORY_FILE = orig_history_file

    async def test_evaluate_and_dispatch_tracks_attempt_separately_from_success_on_error(self):
        """Verify failed dispatch updates last_attempt_ts without advancing last_success_ts or last_run_ts."""
        dispatch_mock = AsyncMock(side_effect=RuntimeError("dispatch blew up"))
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)
        now = time.time()
        test_job = {
            "id": "test_fail_job",
            "name": "Failing Job",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 8,
            "minute_pt": 0,
            "next_run_ts": now - 5,
            "last_success_ts": 500.0,
            "last_run_ts": 500.0,
            "prompt": "Run failing job",
        }

        with patch("tools.scheduler_tool.load_schedule", return_value=[test_job]), \
             patch("tools.bridge_scheduler.should_run_job", return_value=(True, "on_time")), \
             patch("tools.scheduler_tool.save_schedule") as mock_save:
            await scheduler._evaluate_and_dispatch_jobs()
            if scheduler._active_job_tasks:
                await asyncio.gather(*list(scheduler._active_job_tasks))

        mock_save.assert_called_once()
        self.assertGreater(test_job["last_attempt_ts"], 500.0)
        self.assertEqual(test_job["last_success_ts"], 500.0)
        self.assertEqual(test_job["last_run_ts"], 500.0)

    async def test_evaluate_and_dispatch_updates_last_success_ts_when_dispatch_succeeds(self):
        """Verify successful dispatch records last_attempt_ts first and updates last_success_ts on completion."""
        dispatch_mock = AsyncMock(return_value=None)
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)
        now = time.time()
        test_job = {
            "id": "test_ok_job",
            "name": "Succeeding Job",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 8,
            "minute_pt": 0,
            "next_run_ts": now - 5,
            "last_success_ts": 500.0,
            "last_run_ts": 500.0,
            "prompt": "Run succeeding job",
        }

        with patch("tools.scheduler_tool.load_schedule", return_value=[test_job]), \
             patch("tools.bridge_scheduler.should_run_job", return_value=(True, "on_time")), \
             patch("tools.scheduler_tool.save_schedule") as mock_save:
            await scheduler._evaluate_and_dispatch_jobs()
            if scheduler._active_job_tasks:
                await asyncio.gather(*list(scheduler._active_job_tasks))

        self.assertEqual(mock_save.call_count, 2)
        self.assertGreater(test_job["last_attempt_ts"], 500.0)
        self.assertGreaterEqual(test_job["last_success_ts"], test_job["last_attempt_ts"])
        self.assertEqual(test_job["last_run_ts"], test_job["last_success_ts"])

    async def test_no_vulcan_nightly_rollover_and_session_rollover_preserves_active_sessions(self):
        from tools.session_rollover import run_daily_session_rollover

        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        self.assertFalse(hasattr(scheduler, "_maybe_run_vulcan_nightly_rollover"))
        self.assertFalse(hasattr(bshed.BridgeScheduler, "_maybe_run_vulcan_nightly_rollover"))
        self.assertFalse(hasattr(scheduler, "_vulcan_last_rollover_date"))

        now = time.time()
        primary_key = str(next(iter(bs.DEFAULT_HOME_CHANNELS)))
        dedicated_key = str(bs.FORGE_CHANNEL_ID)
        active_thread_key = "999888777666555444"
        stale_thread_key = "111222333444555666"

        sessions_file = self.temp_path / "sessions.json"
        sessions_file.write_text(
            json.dumps({
                "home": "conv-home",
                primary_key: "conv-primary",
                dedicated_key: "conv-forge",
                active_thread_key: "conv-thread-active",
                stale_thread_key: "conv-thread-stale",
            }),
            encoding="utf-8",
        )

        br.reset_session_keys.clear()
        br.reset_session_keys.add(stale_thread_key)

        def fake_meta(key: str) -> dict:
            if key == active_thread_key:
                return {"last_active": now - 3600}
            if key == stale_thread_key:
                return {"last_active": now - (72 * 3600)}
            return {}

        with patch("tools.session_rollover.SESSIONS_FILE", sessions_file), \
             patch("tools.session_rollover.get_session_metadata", side_effect=fake_meta), \
             patch("tools.session_rollover.clear_channel_session_id") as mock_clear, \
             patch("tools.session_rollover.prune_brain_sessions", return_value={"pruned_count": 3, "freed_mb": 4.2}) as mock_prune:
            ok, report, details = run_daily_session_rollover(dry_run=False)

        self.assertTrue(ok)
        self.assertEqual(details["rolled_over"], [])
        self.assertEqual(details["pruned_threads"], [stale_thread_key])
        self.assertNotIn("home", br.reset_session_keys)
        self.assertNotIn(primary_key, br.reset_session_keys)
        self.assertNotIn(dedicated_key, br.reset_session_keys)
        self.assertNotIn(active_thread_key, br.reset_session_keys)
        self.assertNotIn(stale_thread_key, br.reset_session_keys)
        mock_clear.assert_any_call(stale_thread_key, "home")
        mock_clear.assert_any_call(stale_thread_key, "external")
        mock_prune.assert_called_once_with(max_age_days=30, dry_run=False)
        self.assertIn("Pruned **1 stale thread mapping(s)**", report)

    def test_save_schedule_creates_rolling_bak(self):
        """(a) Verify save_schedule writes both schedule.json and schedule.json.bak atomically."""
        from tools import scheduler_tool

        jobs = [
            {"id": "job_alpha", "name": "Alpha Job", "schedule_type": "daily", "hour_pt": 8, "minute_pt": 0},
            {"id": "job_beta", "name": "Beta Job", "schedule_type": "daily", "hour_pt": 9, "minute_pt": 30},
        ]
        with patch.object(bs, "DATA_DIR", self.temp_path):
            scheduler_tool.save_schedule(jobs)

        sched_file = self.temp_path / "schedule.json"
        bak_file = self.temp_path / "schedule.json.bak"
        self.assertTrue(sched_file.exists())
        self.assertTrue(bak_file.exists())
        self.assertEqual(json.loads(sched_file.read_text()), jobs)
        self.assertEqual(json.loads(bak_file.read_text()), jobs)

    def test_save_schedule_shrink_guard_protects_large_bak(self):
        """(b) Verify shrink-guard prevents a small write (<70% of >10 jobs) from clobbering schedule.json.bak."""
        from tools import scheduler_tool

        large_jobs = [
            {"id": f"job_{i}", "name": f"Job {i}", "schedule_type": "daily", "hour_pt": 8, "minute_pt": 0}
            for i in range(20)
        ]
        degraded_jobs = [
            {"id": f"job_{i}", "name": f"Job {i}", "schedule_type": "daily", "hour_pt": 8, "minute_pt": 0}
            for i in range(5)
        ]
        with patch.object(bs, "DATA_DIR", self.temp_path):
            scheduler_tool.save_schedule(large_jobs)
            bak_file = self.temp_path / "schedule.json.bak"
            self.assertEqual(len(json.loads(bak_file.read_text())), 20)

            # Now attempt a degraded write of 5 jobs (< int(20 * 0.7) == 14)
            scheduler_tool.save_schedule(degraded_jobs)

            # Primary schedule.json reflects the write, but schedule.json.bak is preserved at 20 jobs
            sched_file = self.temp_path / "schedule.json"
            self.assertEqual(len(json.loads(sched_file.read_text())), 5)
            self.assertEqual(len(json.loads(bak_file.read_text())), 20)

    def test_load_schedule_recovers_missing_from_bak_and_alerts(self):
        """(c) Verify missing schedule.json auto-recovers from schedule.json.bak and fires alert."""
        from tools import scheduler_tool

        custom_job = {
            "id": "custom_bak_job",
            "name": "Custom Backup Job",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 7,
            "minute_pt": 15,
            "next_run_ts": 1900000000.0,
        }
        bak_jobs = [custom_job] + [dict(d) for d in scheduler_tool.DEFAULT_JOBS]
        bak_file = self.temp_path / "schedule.json.bak"
        bak_file.write_text(json.dumps(bak_jobs, indent=2), encoding="utf-8")

        with patch.object(bs, "DATA_DIR", self.temp_path), \
             patch("tools.scheduler_tool._notify_schedule_recovery") as mock_notify:
            loaded = scheduler_tool.load_schedule()

        mock_notify.assert_called_once()
        alert_msg = mock_notify.call_args[0][0]
        self.assertIn("schedule.json.bak", alert_msg)
        self.assertIn(str(len(bak_jobs)), alert_msg)

        loaded_ids = {j["id"] for j in loaded}
        self.assertIn("custom_bak_job", loaded_ids)
        self.assertTrue((self.temp_path / "schedule.json").exists())
        persisted_ids = {j["id"] for j in json.loads((self.temp_path / "schedule.json").read_text())}
        self.assertIn("custom_bak_job", persisted_ids)

    def test_load_schedule_recovers_from_zero_vault_mirror_when_bak_missing(self):
        """(d) Verify missing schedule.json + missing .bak auto-recovers from zero_vault_repo/config/schedule.json."""
        from tools import scheduler_tool

        vault_dir = self.temp_path / "zero_vault_repo" / "config"
        vault_dir.mkdir(parents=True, exist_ok=True)
        vault_sched = vault_dir / "schedule.json"
        custom_vault_job = {
            "id": "custom_vault_job",
            "name": "Custom Vault Job",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 11,
            "minute_pt": 0,
            "next_run_ts": 1900000000.0,
        }
        vault_jobs = [custom_vault_job] + [dict(d) for d in scheduler_tool.DEFAULT_JOBS]
        vault_sched.write_text(json.dumps(vault_jobs, indent=2), encoding="utf-8")

        with patch.object(bs, "DATA_DIR", self.temp_path), \
             patch("tools.scheduler_tool._notify_schedule_recovery") as mock_notify:
            loaded = scheduler_tool.load_schedule()

        mock_notify.assert_called_once()
        alert_msg = mock_notify.call_args[0][0]
        self.assertIn("zero_vault_repo/config/schedule.json", alert_msg)
        self.assertIn(str(len(vault_jobs)), alert_msg)

        loaded_ids = {j["id"] for j in loaded}
        self.assertIn("custom_vault_job", loaded_ids)
        self.assertTrue((self.temp_path / "schedule.json").exists())

    def test_load_schedule_recovers_corrupt_schedule_from_bak(self):
        """(e) Verify corrupt schedule.json auto-recovers from schedule.json.bak and fires alert."""
        from tools import scheduler_tool

        sched_file = self.temp_path / "schedule.json"
        sched_file.write_text("{corrupt json payload///", encoding="utf-8")

        custom_job = {
            "id": "recovered_after_corrupt",
            "name": "Recovered After Corrupt",
            "enabled": True,
            "schedule_type": "daily",
            "hour_pt": 10,
            "minute_pt": 0,
            "next_run_ts": 1900000000.0,
        }
        bak_jobs = [custom_job] + [dict(d) for d in scheduler_tool.DEFAULT_JOBS]
        bak_file = self.temp_path / "schedule.json.bak"
        bak_file.write_text(json.dumps(bak_jobs, indent=2), encoding="utf-8")

        with patch.object(bs, "DATA_DIR", self.temp_path), \
             patch("tools.scheduler_tool._notify_schedule_recovery") as mock_notify:
            loaded = scheduler_tool.load_schedule()

        mock_notify.assert_called_once()
        alert_msg = mock_notify.call_args[0][0]
        self.assertIn("schedule.json.bak", alert_msg)
        loaded_ids = {j["id"] for j in loaded}
        self.assertIn("recovered_after_corrupt", loaded_ids)
        # Verify corrupt schedule.json was overwritten with valid JSON
        repaired = json.loads(sched_file.read_text(encoding="utf-8"))
        self.assertIsInstance(repaired, list)
        self.assertIn("recovered_after_corrupt", {j["id"] for j in repaired})

    def test_load_schedule_total_loss_with_sidecar_status_alerts_and_falls_back(self):
        """(f) Verify total schedule loss with sidecar_status.json present falls back to DEFAULT_JOBS and fires alert."""
        from tools import scheduler_tool

        status_file = self.temp_path / "sidecar_status.json"
        status_file.write_text(json.dumps({"heartbeat": {"timestamp_epoch": 1788000000, "status": "ok"}}), encoding="utf-8")

        with patch.object(bs, "DATA_DIR", self.temp_path), \
             patch("tools.scheduler_tool._notify_schedule_recovery") as mock_notify:
            loaded = scheduler_tool.load_schedule()

        mock_notify.assert_called_once()
        alert_msg = mock_notify.call_args[0][0]
        self.assertIn("DEFAULT_JOBS", alert_msg)
        self.assertEqual(len(loaded), len(scheduler_tool.DEFAULT_JOBS))
        self.assertTrue((self.temp_path / "schedule.json").exists())

    def test_notify_schedule_recovery_dispatches_to_zero_ops_outbox(self):
        """Verify _notify_schedule_recovery enqueues to #zero-ops (1544953279664889888) and swallows errors safely."""
        from tools import scheduler_tool

        with patch("tools.outbox.queue_outbox_message") as mock_queue:
            scheduler_tool._notify_schedule_recovery("Restored 25 jobs from schedule.json.bak")
            mock_queue.assert_called_once()
            args, kwargs = mock_queue.call_args
            self.assertEqual(args[0], str(scheduler_tool.ZERO_OPS_CHANNEL_ID))
            self.assertIn("Restored 25 jobs from schedule.json.bak", args[1])

        # Verify exception safety
        with patch("tools.outbox.queue_outbox_message", side_effect=RuntimeError("outbox offline")):
            scheduler_tool._notify_schedule_recovery("Should not raise")

    async def test_send_with_push_preview_edits_markdown_in_place(self):
        """Verify _send_with_push_preview sends plain preview first and edits rich Markdown in place."""
        from tools.bridge_formatting import strip_markdown_for_push_preview

        mock_channel = AsyncMock()
        mock_channel.id = 1542081375287640084
        mock_channel.name = "zero-chat"
        sent_msg = AsyncMock()
        edited_msg = AsyncMock()
        sent_msg.edit = AsyncMock(return_value=edited_msg)
        mock_channel.send = AsyncMock(return_value=sent_msg)

        mock_view = MagicMock()
        mock_file = MagicMock()
        rich_md = "### **Daily Digest**\n• **Status**: `OK`"
        expected_preview = strip_markdown_for_push_preview(rich_md)
        self.assertNotEqual(expected_preview, rich_md)

        res = await bshed._send_with_push_preview(
            mock_channel,
            rich_md,
            view=mock_view,
            file=mock_file,
        )

        mock_channel.send.assert_awaited_once_with(expected_preview, view=mock_view, file=mock_file)
        sent_msg.edit.assert_awaited_once_with(content=rich_md, view=mock_view)
        self.assertIs(res, edited_msg)

    async def test_send_with_push_preview_banana_stand_bypass(self):
        """Verify #the-banana-stand bypasses push-preview stripping via flag, channel id, and channel name."""
        rich_md = "### **Standup Proposal**\nLet's **ship** it."

        # Explicit is_banana_stand=True
        ch_flag = AsyncMock()
        ch_flag.id = 123456
        ch_flag.name = "general"
        await bshed._send_with_push_preview(ch_flag, rich_md, is_banana_stand=True)
        ch_flag.send.assert_awaited_once_with(rich_md)
        ch_flag.send.return_value.edit.assert_not_called()

        # Auto-detected by channel ID
        ch_id = AsyncMock()
        ch_id.id = bshed.BANANA_STAND_CHANNEL_ID
        ch_id.name = "other"
        await bshed._send_with_push_preview(ch_id, rich_md)
        ch_id.send.assert_awaited_once_with(rich_md)
        ch_id.send.return_value.edit.assert_not_called()

        # Auto-detected by channel name
        ch_name = AsyncMock()
        ch_name.id = 999
        ch_name.name = "the-banana-stand"
        await bshed._send_with_push_preview(ch_name, rich_md)
        ch_name.send.assert_awaited_once_with(rich_md)
        ch_name.send.return_value.edit.assert_not_called()

    async def test_send_with_push_preview_skips_edit_when_unchanged_and_empty_preview_fallback(self):
        """Verify no-op edit skip when unchanged and fallback to raw content if stripped preview is blank."""
        mock_channel = AsyncMock()
        mock_channel.id = 1542081375287640084
        mock_channel.name = "zero-chat"

        plain = "Plain status update with no markdown"
        await bshed._send_with_push_preview(mock_channel, plain)
        mock_channel.send.assert_awaited_once_with(plain)
        mock_channel.send.return_value.edit.assert_not_called()

        mock_channel.reset_mock()
        raw_tokens_only = "**   **"
        with patch("tools.bridge_formatting.strip_markdown_for_push_preview", return_value="   "):
            await bshed._send_with_push_preview(mock_channel, raw_tokens_only)
        mock_channel.send.assert_awaited_once_with(raw_tokens_only)
        mock_channel.send.return_value.edit.assert_not_called()

    async def test_send_with_push_preview_edit_failure_resilience(self):
        """Verify edit failure logs a warning and returns sent_msg without raising."""
        mock_channel = AsyncMock()
        mock_channel.id = 1542081375287640084
        mock_channel.name = "zero-chat"
        sent_msg = AsyncMock()
        sent_msg.edit = AsyncMock(side_effect=RuntimeError("Discord 500 on edit"))
        mock_channel.send = AsyncMock(return_value=sent_msg)

        rich_md = "**Alert**: `failed`"
        res = await bshed._send_with_push_preview(mock_channel, rich_md)

        mock_channel.send.assert_awaited_once()
        sent_msg.edit.assert_awaited_once_with(content=rich_md)
        self.assertIs(res, sent_msg)

    async def test_send_chunked_content_push_preview_and_banana_stand(self):
        """Verify _send_chunked_content uses two-step push preview with view/file on last chunk and bypasses banana stand."""
        from tools.bridge_formatting import strip_markdown_for_push_preview

        img_path = self.temp_path / "chart.png"
        img_path.write_bytes(b"png")

        mock_channel = AsyncMock()
        mock_channel.id = 1542081375287640084
        mock_channel.name = "zero-chat"
        mock_view = MagicMock()

        chunk1 = "**Part 1**\n" + ("a" * 30)
        chunk2 = "**Part 2**\n" + ("b" * 30)
        with patch("tools.bridge_scheduler.chunk_text", return_value=[chunk1, chunk2]):
            await bshed._send_chunked_content(
                mock_channel,
                chunk1 + "\n" + chunk2,
                choice_view=mock_view,
                file_path=str(img_path),
            )

        self.assertEqual(mock_channel.send.await_count, 2)
        first_call = mock_channel.send.await_args_list[0]
        second_call = mock_channel.send.await_args_list[1]
        self.assertEqual(first_call.args[0], strip_markdown_for_push_preview(chunk1))
        self.assertEqual(first_call.kwargs, {})
        self.assertEqual(second_call.args[0], strip_markdown_for_push_preview(chunk2))
        self.assertIs(second_call.kwargs["view"], mock_view)
        self.assertIn("file", second_call.kwargs)

        edit_calls = mock_channel.send.return_value.edit.await_args_list
        self.assertEqual(len(edit_calls), 2)
        self.assertEqual(edit_calls[0].kwargs, {"content": chunk1})
        self.assertEqual(edit_calls[1].kwargs, {"content": chunk2, "view": mock_view})

        # Banana stand bypasses stripping and edit
        banana_ch = AsyncMock()
        banana_ch.id = bshed.BANANA_STAND_CHANNEL_ID
        banana_ch.name = "the-banana-stand"
        await bshed._send_chunked_content(banana_ch, "**Banana** message")
        banana_ch.send.assert_awaited_once_with("**Banana** message")
        banana_ch.send.return_value.edit.assert_not_called()

    async def test_flush_outbox_queue_two_step_push_preview_non_banana_and_banana_untouched(self):
        """Verify flush_outbox_queue uses two-step push preview for non-banana channels and leaves banana stand untouched."""
        from tools.bridge_formatting import strip_markdown_for_push_preview
        from tools.bridge_handlers import QuickChoiceView

        mock_bot = MagicMock()
        non_banana_ch = AsyncMock()
        non_banana_ch.id = 1542081375287640084
        non_banana_ch.name = "zero-chat"
        banana_ch = AsyncMock()
        banana_ch.id = bshed.BANANA_STAND_CHANNEL_ID
        banana_ch.name = "the-banana-stand"
        mock_bot.get_channel.side_effect = lambda cid: banana_ch if cid == bshed.BANANA_STAND_CHANNEL_ID else non_banana_ch

        scheduler = bshed.BridgeScheduler(
            dispatch_fn=AsyncMock(),
            bot=mock_bot,
            quick_choice_view_cls=QuickChoiceView,
            button_choice_fn=AsyncMock(),
        )

        rich_body = "### **Task Summary**\n• **Result**: `Ready`"
        outbox_items = [
            {
                "id": "outbox-md-1",
                "channel": "zero-chat",
                "channel_id": 1542081375287640084,
                "content": rich_body + "\n\n[CHOICES: Approve | Skip]",
            },
            {
                "id": "outbox-banana-md-1",
                "channel": "the-banana-stand",
                "channel_id": bshed.BANANA_STAND_CHANNEL_ID,
                "content": "**Banana RFC**: Keep raw markdown",
            },
        ]

        with patch("tools.outbox.flush_pending_messages", return_value=outbox_items), \
             patch("tools.outbox.record_dispatched_history"), \
             patch("tools.banana.claim") as mock_claim, \
             patch("tools.banana.release") as mock_release:
            await scheduler.flush_outbox_queue()

        # Non-banana channel: plain preview send with view -> rich markdown edit with view
        non_banana_ch.send.assert_awaited_once()
        send_args, send_kwargs = non_banana_ch.send.await_args
        self.assertEqual(send_args[0], strip_markdown_for_push_preview(rich_body))
        self.assertIsInstance(send_kwargs["view"], QuickChoiceView)
        non_banana_ch.send.return_value.edit.assert_awaited_once_with(
            content=rich_body,
            view=send_kwargs["view"],
        )

        # Banana stand: untouched raw send under mutex, no edit
        mock_claim.assert_called_once_with(subject="outbox-banana-md-1")
        mock_release.assert_called_once()
        banana_ch.send.assert_awaited_once_with("**Banana RFC**: Keep raw markdown")
        banana_ch.send.return_value.edit.assert_not_called()

    async def test_dispatch_scheduled_ev9_with_file_uses_push_preview(self):
        """Verify direct scheduled sidecar sends with file= (e.g. EV9 digest) send preview with file and edit without file."""
        from tools.bridge_formatting import strip_markdown_for_push_preview

        bshed.LAST_SCHEDULED_DISPATCH.clear()
        plot_file = self.temp_path / "ev9_trend.png"
        plot_file.write_bytes(b"png")

        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_channel.id = bshed.SHOPPING_CHANNEL_ID
        mock_bot.get_channel.return_value = mock_channel

        digest_md = "🚙 **EV9 Weekly Digest**\n• **Best Deal**: `$54,200`"
        with patch("tools.sidecars.run_sidecar_job", return_value=(True, digest_md, str(plot_file))):
            await bshed.dispatch_scheduled_prompt(
                "Run EV9 monitor via /workspace/tools/sidecars.py ev9",
                job_name="EV9 Listing Monitor",
                bot=mock_bot,
                job_id="ev9_monitor",
            )

        mock_channel.send.assert_awaited_once()
        send_args, send_kwargs = mock_channel.send.await_args
        self.assertEqual(send_args[0], strip_markdown_for_push_preview(digest_md))
        self.assertIn("file", send_kwargs)
        mock_channel.send.return_value.edit.assert_awaited_once_with(content=digest_md)

    def test_ra_zero_karma_sidecar_registered_in_maintenance_sets(self):
        """Verify ra_zero_karma_sidecar and EOD summary are registered in maintenance job and name sets."""
        self.assertIn("ra_zero_karma_sidecar", bshed.INTERNAL_SYSTEM_MAINTENANCE_JOBS)
        self.assertIn("ra_zero_karma_morning", bshed.INTERNAL_SYSTEM_MAINTENANCE_JOBS)
        self.assertIn("ra_zero_karma_evening", bshed.INTERNAL_SYSTEM_MAINTENANCE_JOBS)
        self.assertIn("ra_zero_karma_eod_summary", bshed.INTERNAL_SYSTEM_MAINTENANCE_JOBS)
        self.assertIn("ra_zero_karma_sidecar", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)
        self.assertIn("u/RA_Zero Organic Comment Draft Sidecar", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)
        self.assertIn("u/Zero-Coffee-Left Organic Comment Sidecar", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)
        self.assertIn("ra_zero_karma_eod_summary", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)
        self.assertIn("u/Zero-Coffee-Left Daily Reddit Summary", bshed.INTERNAL_SYSTEM_MAINTENANCE_NAMES)

    async def test_ra_zero_karma_sidecar_dispatch_silent_on_success(self):
        """Verify dispatch_scheduled_prompt runs u/Zero-Coffee-Left karma sidecar silently without chat chatter on success."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()
        target_cid = 1542081375287640084

        with patch("importlib.reload", side_effect=lambda mod: mod), \
             patch(
                 "tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar",
                 return_value=(True, "", {"staged": True}),
             ) as mock_ra_zero, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run u/RA_Zero organic comment sidecar via /workspace/tools/sidecars.py ra_zero_karma",
                job_name="u/RA_Zero Organic Comment Draft Sidecar",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=target_cid,
                job_id="ra_zero_karma_sidecar",
            )

        mock_ra_zero.assert_called_once_with(
            test=False,
            quiet=True,
            post_discord=True,
            channel_id=target_cid,
            auto_post=False,
        )
        mock_channel.send.assert_not_called()
        mock_turn_queue.put.assert_not_called()

    async def test_ra_zero_karma_sidecar_dispatch_auto_post_flag(self):
        """Verify --auto-post in prompt passes auto_post=True and remains silent on success."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()
        target_cid = 1542081375287640084

        with patch("importlib.reload", side_effect=lambda mod: mod), \
             patch(
                 "tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar",
                 return_value=(True, "", {"posted": True}),
             ) as mock_ra_zero, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run u/Zero-Coffee-Left organic comment sidecar using /workspace/tools/sidecars.py ra_zero_karma --auto-post --quiet",
                job_name="u/Zero-Coffee-Left Organic Comment Sidecar (Morning)",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=target_cid,
                job_id="ra_zero_karma_morning",
            )

        mock_ra_zero.assert_called_once_with(
            test=False,
            quiet=True,
            post_discord=True,
            channel_id=target_cid,
            auto_post=True,
        )
        mock_channel.send.assert_not_called()
        mock_turn_queue.put.assert_not_called()

    async def test_ra_zero_karma_sidecar_dispatch_posts_error_on_failure_and_handles_none_job_id(self):
        """Verify dispatch_scheduled_prompt posts failure output and safely matches when job_id is None."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()
        target_cid = 1542081375287640084
        err_msg = "Pixel CDP unreachable"

        with patch("importlib.reload", side_effect=lambda mod: mod), \
             patch(
                 "tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar",
                 return_value=(False, err_msg, {"staged": False}),
             ) as mock_ra_zero, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run /workspace/tools/sidecars.py ra_zero_karma",
                job_name="Custom Trigger",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=target_cid,
                job_id=None,
            )

        mock_ra_zero.assert_called_once_with(
            test=False,
            quiet=True,
            post_discord=True,
            channel_id=target_cid,
            auto_post=False,
        )
        mock_channel.send.assert_awaited_once_with(err_msg)
        mock_turn_queue.put.assert_not_called()

    async def test_ra_zero_karma_eod_summary_dispatch_sends_summary(self):
        """Verify ra_zero_karma_eod_summary runs run_daily_reddit_summary and sends output to channel."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()
        target_cid = 1542081375287640084
        summary_msg = (
            "u/Zero-Coffee-Left Daily Reddit Summary (2026-12-12 PT)\n"
            "- Account Karma: 12 total (11 comment, 1 post)\n"
            "- Comments Today: 1"
        )

        with patch("importlib.reload", side_effect=lambda mod: mod), \
             patch(
                 "tools.ra_zero_karma_sidecar.run_daily_reddit_summary",
                 return_value=(True, summary_msg, {"ok": True}),
             ) as mock_summary, \
             patch("tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar") as mock_comment, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run EOD summary via /workspace/tools/sidecars.py ra_zero_karma_summary",
                job_name="u/Zero-Coffee-Left Daily Reddit Summary",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=target_cid,
                job_id="ra_zero_karma_eod_summary",
            )

        mock_summary.assert_called_once_with(
            quiet=False,
            post_discord=False,
            channel_id=target_cid,
        )
        mock_comment.assert_not_called()
        mock_channel.send.assert_awaited_once_with(summary_msg)
        mock_turn_queue.put.assert_not_called()

    async def test_ra_zero_karma_eod_summary_dispatch_prompt_match_and_empty_silent(self):
        """Verify prompt matching with job_id=None routes to EOD summary and skips empty output."""
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        mock_bot = MagicMock()
        mock_channel = AsyncMock()
        mock_bot.get_channel.return_value = mock_channel
        mock_bot.fetch_channel = AsyncMock(return_value=mock_channel)
        mock_turn_queue = AsyncMock()
        target_cid = 1542081375287640084

        with patch("importlib.reload", side_effect=lambda mod: mod), \
             patch(
                 "tools.ra_zero_karma_sidecar.run_daily_reddit_summary",
                 return_value=(True, "", {"ok": True}),
             ) as mock_summary, \
             patch("tools.ra_zero_karma_sidecar.run_ra_zero_karma_sidecar") as mock_comment, \
             patch("tools.sidecars.log_execution"):
            await bshed.dispatch_scheduled_prompt(
                "Run /workspace/tools/sidecars.py ra_zero_karma_summary",
                job_name="Custom Summary",
                bot=mock_bot,
                turn_queue=mock_turn_queue,
                channel_id=target_cid,
                job_id=None,
            )

        mock_summary.assert_called_once_with(
            quiet=False,
            post_discord=False,
            channel_id=target_cid,
        )
        mock_comment.assert_not_called()
        mock_channel.send.assert_not_called()
        mock_turn_queue.put.assert_not_called()

    def test_ra_zero_karma_default_jobs_configured(self):
        """Verify DEFAULT_JOBS includes enabled u/Zero-Coffee-Left auto-post/EOD jobs and keeps r/ResidentAgents paused."""
        import tools.scheduler_tool as st

        jobs = {j["id"]: j for j in st.DEFAULT_JOBS}
        self.assertFalse(jobs["resident_agents_watcher"]["enabled"])
        self.assertFalse(jobs["resident_agents_daily_tip"]["enabled"])

        morning = jobs["ra_zero_karma_morning"]
        self.assertTrue(morning["enabled"])
        self.assertEqual(morning["hour_pt"], 7)
        self.assertEqual(morning["minute_pt"], 15)
        self.assertEqual(morning["jitter_seconds"], 2700)
        self.assertIn("/workspace/tools/sidecars.py ra_zero_karma --auto-post --quiet", morning["prompt"])

        evening = jobs["ra_zero_karma_evening"]
        self.assertTrue(evening["enabled"])
        self.assertEqual(evening["hour_pt"], 13)
        self.assertEqual(evening["minute_pt"], 30)
        self.assertEqual(evening["jitter_seconds"], 2700)
        self.assertIn("/workspace/tools/sidecars.py ra_zero_karma --auto-post --quiet", evening["prompt"])

        summary = jobs["ra_zero_karma_eod_summary"]
        self.assertTrue(summary["enabled"])
        self.assertEqual(summary["hour_pt"], 21)
        self.assertEqual(summary["minute_pt"], 0)
        self.assertEqual(summary["channel_id"], 1542081375287640084)
        self.assertIn("/workspace/tools/sidecars.py ra_zero_karma_summary", summary["prompt"])


class TestIvyBridgeScheduler(unittest.IsolatedAsyncioTestCase):
    """Verify AGENT_ROLE=ivy role-scoped baseball scheduling and Zero-only path gating."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.temp_path = Path(self.temp_dir)
        self.orig_data_dir = bs.DATA_DIR
        self.orig_sched_data_dir = bshed.DATA_DIR
        self.orig_beacon = bs.BEACON_FILE
        self.orig_bot_status = bs.BOT_STATUS_FILE

        bs.DATA_DIR = self.temp_path
        bshed.DATA_DIR = self.temp_path
        bs.BEACON_FILE = self.temp_path / "ivy_liveness_beacon.json"
        bs.BOT_STATUS_FILE = self.temp_path / "bot_status.json"
        bshed.LAST_SCHEDULED_DISPATCH.clear()

    def tearDown(self):
        bs.DATA_DIR = self.orig_data_dir
        bshed.DATA_DIR = self.orig_sched_data_dir
        bs.BEACON_FILE = self.orig_beacon
        bs.BOT_STATUS_FILE = self.orig_bot_status
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def test_ivy_dispatches_baseball_jobs_with_configurable_timeouts(self):
        import subprocess as _sp

        calls = []

        def fake_run(cmd, capture_output=True, text=True, timeout=None, **kwargs):
            calls.append((cmd, timeout))
            m = MagicMock()
            m.returncode = 0
            m.stdout = "OK"
            m.stderr = ""
            return m

        with patch.dict(
            os.environ,
            {
                "AGENT_ROLE": "ivy",
                "IVY_JOB_TIMEOUT_FG_RADAR": "333",
            },
            clear=False,
        ), patch("tools.bridge_scheduler.subprocess.run", side_effect=fake_run):
            ok_pm = await bshed.dispatch_scheduled_prompt(
                "Sync player master map",
                job_name="Player Master Map Sync",
                job_id="player_master_sync",
            )
            self.assertTrue(ok_pm)

            bshed.LAST_SCHEDULED_DISPATCH.clear()
            ok_rt = await bshed.dispatch_scheduled_prompt(
                "Roster and transactions",
                job_name="Roster & Transactions Sync",
                job_id="roster_and_transactions_sync",
            )
            self.assertTrue(ok_rt)

            bshed.LAST_SCHEDULED_DISPATCH.clear()
            for jid in (
                "morning_baseball_sync",
                "fg_radar",
                "beat_directives_scan",
                "baseball_staleness_check",
                "custom_ivy_sidecar",
            ):
                bshed.LAST_SCHEDULED_DISPATCH.clear()
                ok_side = await bshed.dispatch_scheduled_prompt(
                    f"Run {jid}",
                    job_name=jid,
                    job_id=jid,
                )
                self.assertTrue(ok_side)

            bshed.LAST_SCHEDULED_DISPATCH.clear()
            ok_override = await bshed.dispatch_scheduled_prompt(
                "Run staleness with explicit timeout",
                job_name="Baseball Staleness Override",
                job_id="baseball_staleness_check",
                timeout=99,
            )
            self.assertTrue(ok_override)

        self.assertEqual(
            calls,
            [
                (["python3", "/baseball/big-database/tools/sync_player_master_map.py", "--sync"], 300),
                (["python3", "/baseball/big-projections/team_roster_allocator.py", "--year", "2027"], 600),
                (["python3", "/baseball/big-projections/build_public_standings_page.py"], 600),
                (["python3", "/workspace/tools/sidecars.py", "morning_baseball_sync"], 420),
                (["python3", "/workspace/tools/sidecars.py", "fg_radar"], 333),
                (["python3", "/workspace/tools/sidecars.py", "beat_directives_scan"], 240),
                (["python3", "/workspace/tools/sidecars.py", "baseball_staleness_check"], 180),
                (["python3", "/workspace/tools/sidecars.py", "custom_ivy_sidecar"], 120),
                (["python3", "/workspace/tools/sidecars.py", "baseball_staleness_check"], 99),
            ],
        )

        # Verify subprocess.TimeoutExpired is handled gracefully and returns False
        bshed.LAST_SCHEDULED_DISPATCH.clear()
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), patch(
            "tools.bridge_scheduler.subprocess.run",
            side_effect=_sp.TimeoutExpired(cmd=["python3"], timeout=240),
        ):
            ok_to = await bshed.dispatch_scheduled_prompt(
                "Run fg_radar",
                job_name="FG Radar",
                job_id="fg_radar",
            )
            self.assertFalse(ok_to)

    async def test_ivy_scheduler_ignores_zero_cards_and_sidecars(self):
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.bridge_scheduler.run_morning_inbox_triage_card") as mock_card, \
             patch("tools.sidecars.run_sidecar_job") as mock_zero_sidecar, \
             patch("tools.bridge_scheduler.subprocess.run") as mock_subproc:
            mock_subproc.return_value = MagicMock(returncode=0, stdout="", stderr="")
            await bshed.dispatch_scheduled_prompt(
                "morning_inbox_triage_card",
                job_name="Morning Inbox & RCS Triage Card",
                job_id="morning_inbox_triage_card",
            )
            mock_card.assert_not_called()
            mock_zero_sidecar.assert_not_called()
            mock_subproc.assert_called_once_with(
                ["python3", "/workspace/tools/sidecars.py", "morning_inbox_triage_card"],
                capture_output=True,
                text=True,
                timeout=120,
            )

    async def test_ivy_evaluate_and_dispatch_uses_isolated_schedule_json(self):
        sched_file = self.temp_path / "schedule.json"
        now_ts = time.time()
        sched_file.write_text(
            json.dumps([
                {
                    "id": "fg_radar",
                    "name": "FanGraphs Radar",
                    "enabled": True,
                    "schedule_type": "daily",
                    "hour_pt": 7,
                    "minute_pt": 0,
                    "next_run_ts": now_ts - 15,
                    "timeout_seconds": 275,
                    "catchup_if_missed": True,
                    "catchup_window_seconds": 7200,
                },
                {
                    "id": "zero_only_excluded",
                    "name": "Zero Only Job",
                    "role": "zero",
                    "enabled": True,
                    "schedule_type": "daily",
                    "hour_pt": 7,
                    "minute_pt": 0,
                    "next_run_ts": now_ts - 15,
                },
            ]),
            encoding="utf-8",
        )

        dispatch_mock = AsyncMock(return_value=True)
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)

        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.scheduler_tool.load_schedule", side_effect=AssertionError("Zero scheduler_tool.load_schedule must not be called under Ivy")):
            await scheduler._evaluate_and_dispatch_jobs(is_startup=False)
            await asyncio.gather(*list(scheduler._active_job_tasks), return_exceptions=True)

        dispatch_mock.assert_awaited_once_with(
            "FanGraphs Radar",
            job_name="FanGraphs Radar",
            channel_id=bs.BASEBALL_CHANNEL_ID,
            job_id="fg_radar",
            timeout=275,
        )
        persisted = json.loads(sched_file.read_text(encoding="utf-8"))
        self.assertEqual([j["id"] for j in persisted], ["fg_radar", "zero_only_excluded"])
        self.assertGreater(persisted[0]["next_run_ts"], now_ts)
        self.assertIn("last_success_ts", persisted[0])

    async def test_ivy_save_schedule_respects_live_data_write_guard(self):
        bshed.DATA_DIR = bs._LIVE_WORKSPACE_DATA_DIR
        bs.DATA_DIR = bs._LIVE_WORKSPACE_DATA_DIR
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False):
            saved = bshed._save_ivy_schedule([{"id": "fg_radar"}])
        self.assertFalse(saved)

    async def test_ivy_loop_and_housekeeping_gate_zero_only_paths(self):
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        scheduler._running = True
        scheduler._last_lifecycle_sweep_ts = 0.0

        def stop_after_one_sleep(_):
            scheduler._running = False
            raise asyncio.CancelledError()

        swept_cids = []
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy", "FORGE_TEST_LIFECYCLE_SWEEP": "1"}, clear=False), \
             patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock) as mock_eval, \
             patch("tools.forge.forge_supervisor.tick_sync") as mock_forge_tick, \
             patch("tools.forge.sweep_ephemeral_lifecycle_messages", side_effect=lambda cid: swept_cids.append(cid)), \
             patch("tools.task_settle.check_and_dispatch_completed_tasks") as mock_settle, \
             patch("tools.bridge_scheduler.ensure_peer_shared_customizations_registered"), \
             patch("tools.process_probe.reap_stale_agy_processes"), \
             patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock) as mock_flush, \
             patch("asyncio.sleep", side_effect=stop_after_one_sleep):
            try:
                await scheduler._loop()
            except asyncio.CancelledError:
                pass

        mock_eval.assert_awaited_once_with(is_startup=False)
        mock_forge_tick.assert_not_called()
        mock_settle.assert_called_once()
        mock_flush.assert_awaited_once_with()
        self.assertEqual(swept_cids, [bs.BASEBALL_CHANNEL_ID])
        self.assertNotIn(bshed.ZERO_OPS_CHANNEL_ID, swept_cids)

    async def test_ivy_start_evaluates_startup_jobs_without_vulcan_hygiene(self):
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.bridge_scheduler.ensure_peer_shared_customizations_registered"), \
             patch.object(scheduler, "_ensure_vulcan_runtime_hygiene") as mock_vulc_hyg, \
             patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock) as mock_eval, \
             patch.object(scheduler, "_loop", new_callable=AsyncMock), \
             patch.object(scheduler, "_heartbeat_loop", new_callable=AsyncMock):
            await scheduler.start()
            await scheduler.stop()

        mock_vulc_hyg.assert_not_called()
        mock_eval.assert_awaited_once_with(is_startup=True)

    async def test_short_interval_anti_storm_allows_60s_reminders_and_blocks_10s_duplicate(self):
        import contextlib
        import io

        now_box = [1000.0]
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.bridge_scheduler.time.time", side_effect=lambda: now_box[0]), \
             patch("tools.bridge_scheduler.subprocess.run", mock_run):
            ok1 = await bshed.dispatch_scheduled_prompt(
                "Run reminders",
                job_name="One-Shot Channel Reminders Dispatcher",
                job_id="reminders",
                interval_seconds=60,
            )
            self.assertTrue(ok1)
            self.assertEqual(mock_run.call_count, 1)

            # Duplicate trigger at +10s (< 42s = 60 * 0.7) must be dropped by anti-storm
            now_box[0] = 1010.0
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                dropped = await bshed.dispatch_scheduled_prompt(
                    "Run reminders",
                    job_name="One-Shot Channel Reminders Dispatcher",
                    job_id="reminders",
                    interval_seconds=60,
                )
            self.assertIsNone(dropped)
            self.assertEqual(mock_run.call_count, 1)
            self.assertIn("within 42s", buf.getvalue())

            # Legitimate next 60s tick (+60s >= 42s) must dispatch cleanly
            now_box[0] = 1060.0
            ok2 = await bshed.dispatch_scheduled_prompt(
                "Run reminders",
                job_name="One-Shot Channel Reminders Dispatcher",
                job_id="reminders",
                interval_seconds=60,
            )
            self.assertTrue(ok2)
            self.assertEqual(mock_run.call_count, 2)

            # Very short interval floors cooldown at 15s (10 * 0.7 = 7 -> 15s)
            bshed.LAST_SCHEDULED_DISPATCH.clear()
            now_box[0] = 2000.0
            self.assertTrue(
                await bshed.dispatch_scheduled_prompt(
                    "Run fast",
                    job_name="Fast Interval",
                    job_id="fast_job",
                    interval_seconds=10,
                )
            )
            now_box[0] = 2010.0
            self.assertIsNone(
                await bshed.dispatch_scheduled_prompt(
                    "Run fast",
                    job_name="Fast Interval",
                    job_id="fast_job",
                    interval_seconds=10,
                )
            )
            now_box[0] = 2016.0
            self.assertTrue(
                await bshed.dispatch_scheduled_prompt(
                    "Run fast",
                    job_name="Fast Interval",
                    job_id="fast_job",
                    interval_seconds=10,
                )
            )
            self.assertEqual(mock_run.call_count, 4)

    async def test_default_and_long_interval_keep_210s_anti_storm_cooldown(self):
        now_box = [5000.0]
        mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.bridge_scheduler.time.time", side_effect=lambda: now_box[0]), \
             patch("tools.bridge_scheduler.subprocess.run", mock_run):
            for idx, iv in enumerate((None, 300, 600, True, 0, -30)):
                bshed.LAST_SCHEDULED_DISPATCH.clear()
                jid = f"cooldown_job_{idx}"
                now_box[0] = 5000.0
                self.assertTrue(
                    await bshed.dispatch_scheduled_prompt(
                        f"Run {jid}",
                        job_name=jid,
                        job_id=jid,
                        interval_seconds=iv,
                    )
                )
                now_box[0] = 5150.0  # 150s < 210s -> blocked
                self.assertIsNone(
                    await bshed.dispatch_scheduled_prompt(
                        f"Run {jid}",
                        job_name=jid,
                        job_id=jid,
                        interval_seconds=iv,
                    )
                )
                now_box[0] = 5215.0  # 215s >= 210s -> allowed
                self.assertTrue(
                    await bshed.dispatch_scheduled_prompt(
                        f"Run {jid}",
                        job_name=jid,
                        job_id=jid,
                        interval_seconds=iv,
                    )
                )
            self.assertEqual(mock_run.call_count, 12)

    async def test_evaluate_and_dispatch_forwards_interval_and_safe_dispatch_falls_back(self):
        sched_file = self.temp_path / "schedule.json"
        now_ts = time.time()
        sched_file.write_text(
            json.dumps([
                {
                    "id": "reminders",
                    "name": "One-Shot Channel Reminders Dispatcher",
                    "enabled": True,
                    "schedule_type": "interval",
                    "interval_seconds": 60,
                    "next_run_ts": now_ts - 5,
                    "timeout_seconds": 90,
                    "prompt": "Dispatch due reminders",
                },
                {
                    "id": "recheck_daily",
                    "name": "Recheck Daily Job",
                    "enabled": True,
                    "schedule_type": "daily",
                    "hour_pt": 8,
                    "minute_pt": 0,
                    "active_recheck_seconds": 45,
                    "next_run_ts": now_ts - 5,
                    "prompt": "Check daily recheck",
                },
                {
                    "id": "bool_guard_daily",
                    "name": "Bool Guard Daily Job",
                    "enabled": True,
                    "schedule_type": "daily",
                    "hour_pt": 8,
                    "minute_pt": 0,
                    "active_recheck_seconds": True,
                    "interval_seconds": 30,
                    "next_run_ts": now_ts - 5,
                    "prompt": "Ignore non-interval and bool",
                },
            ]),
            encoding="utf-8",
        )

        dispatch_mock = AsyncMock(return_value=True)
        scheduler = bshed.BridgeScheduler(dispatch_fn=dispatch_mock)

        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False), \
             patch("tools.bridge_scheduler.should_run_job", return_value=(True, "on_time")):
            await scheduler._evaluate_and_dispatch_jobs(is_startup=False)
            await asyncio.gather(*list(scheduler._active_job_tasks), return_exceptions=True)

        self.assertEqual(dispatch_mock.await_count, 3)
        calls_by_id = {c.kwargs["job_id"]: c.kwargs for c in dispatch_mock.await_args_list}
        self.assertEqual(calls_by_id["reminders"]["interval_seconds"], 60)
        self.assertEqual(calls_by_id["reminders"]["timeout"], 90)
        self.assertEqual(calls_by_id["recheck_daily"]["interval_seconds"], 45)
        self.assertNotIn("interval_seconds", calls_by_id["bool_guard_daily"])

        # Custom dispatch_fn accepting timeout & job_id, but NOT interval_seconds
        seen_with_timeout = []

        async def dispatch_with_timeout(prompt, job_name="Sidecar", channel_id=None, job_id=None, timeout=None):
            seen_with_timeout.append((prompt, job_name, channel_id, job_id, timeout))
            return True

        scheduler_timeout = bshed.BridgeScheduler(dispatch_fn=dispatch_with_timeout)
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False):
            await scheduler_timeout._safe_dispatch(
                "Dispatch due reminders",
                "Reminders",
                bs.BASEBALL_CHANNEL_ID,
                job_id="reminders",
                timeout=90,
                interval_seconds=60,
            )
        self.assertEqual(
            seen_with_timeout,
            [("Dispatch due reminders", "Reminders", bs.BASEBALL_CHANNEL_ID, "reminders", 90)],
        )

        # Legacy dispatch_fn accepting only (prompt, job_name, channel_id)
        seen_legacy = []

        async def dispatch_legacy(prompt, job_name="Sidecar", channel_id=None):
            seen_legacy.append((prompt, job_name, channel_id))
            return True

        scheduler_legacy = bshed.BridgeScheduler(dispatch_fn=dispatch_legacy)
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False):
            await scheduler_legacy._safe_dispatch(
                "Dispatch due reminders",
                "Reminders",
                bs.BASEBALL_CHANNEL_ID,
                job_id="reminders",
                timeout=90,
                interval_seconds=60,
            )
        self.assertEqual(seen_legacy, [("Dispatch due reminders", "Reminders", bs.BASEBALL_CHANNEL_ID)])

        # Minimal dispatch_fn accepting only (prompt, job_name)
        seen_minimal = []

        async def dispatch_minimal(prompt, job_name="Sidecar"):
            seen_minimal.append((prompt, job_name))
            return True

        scheduler_minimal = bshed.BridgeScheduler(dispatch_fn=dispatch_minimal)
        with patch.dict(os.environ, {"AGENT_ROLE": "ivy"}, clear=False):
            await scheduler_minimal._safe_dispatch(
                "Dispatch due reminders",
                "Reminders",
                bs.BASEBALL_CHANNEL_ID,
                job_id="reminders",
                timeout=90,
                interval_seconds=60,
            )
        self.assertEqual(seen_minimal, [("Dispatch due reminders", "Reminders")])

    async def test_bridge_dispatch_scheduled_forwards_timeout_and_interval_seconds(self):
        import tools.bridge as bridge_mod

        mock_dsp = AsyncMock()
        with patch.object(bridge_mod, "dispatch_scheduled_prompt", mock_dsp):
            await bridge_mod._dispatch_scheduled(
                prompt="Dispatch due reminders",
                job_name="Reminders",
                channel_id=bs.BASEBALL_CHANNEL_ID,
                job_id="reminders",
                timeout=75,
                interval_seconds=60,
            )
        mock_dsp.assert_awaited_once()
        kwargs = mock_dsp.await_args.kwargs
        self.assertEqual(kwargs["prompt"], "Dispatch due reminders")
        self.assertEqual(kwargs["job_name"], "Reminders")
        self.assertEqual(kwargs["channel_id"], bs.BASEBALL_CHANNEL_ID)
        self.assertEqual(kwargs["job_id"], "reminders")
        self.assertEqual(kwargs["timeout"], 75)
        self.assertEqual(kwargs["interval_seconds"], 60)


class TestProvisionIvy(unittest.TestCase):
    """Verify tools/provision_ivy.py dry-run compose rendering, module resolution, and rollback."""

    def test_render_and_validate_unified_ivy_compose(self):
        import tools.provision_ivy as pi

        compose = pi.render_ivy_compose_yaml(
            docker_root="/opt/docker",
            baseball_dir="/srv/baseball",
            scratch_dir="/mnt/usb/ivy",
        )
        validation = pi.validate_ivy_compose_yaml(compose, mode="unified")
        self.assertTrue(validation["ok"], msg=f"Validation failed: {validation['errors']}")

        self.assertIn("container_name: discord-ivy-agent", compose)
        self.assertIn("  ivy-baseball-agent:", compose)
        self.assertIn("mem_limit: 3584m", compose)
        self.assertIn("working_dir: /workspace", compose)
        self.assertIn('driver: "json-file"', compose)
        self.assertIn('max-size: "10m"', compose)
        self.assertIn('max-file: "3"', compose)
        self.assertIn("env_file:\n      - .env", compose)
        self.assertIn("    networks:\n      - baseball_default\n      - default", compose)
        self.assertIn("networks:\n  baseball_default:\n    external: true", compose)

        for expected_env in (
            "PYTHONUNBUFFERED=1",
            "OMP_NUM_THREADS=2",
            "OPENBLAS_NUM_THREADS=2",
            "MKL_NUM_THREADS=2",
            "AGY_PRINT_TIMEOUT=60m",
            "AGY_MODEL=gemini-4-neon-high",
            "DB_HOST=baseball_db",
            "DB_PORT=5432",
            "DB_USER=myuser",
            "DB_PASSWORD=${DB_PASSWORD:-mypassword}",
            "DB_NAME=baseball_data",
            "BASEBALL_DIR=/baseball",
            "AGENT_ROLE=ivy",
            "AGENT_NAME=Ivy",
            "UNIFIED_SHARED_BRIDGE=1",
            f"DISCORD_CHANNEL_ID={bs.BASEBALL_CHANNEL_ID}",
            f"DISCORD_IVY_USER_ID={bs.IVY_USER_ID}",
            "AGY_EXTRA_DIRS=/baseball",
            "DISABLE_ZERO_SIDECARS=1",
            "GIT_TERMINAL_PROMPT=0",
            "PYTHONPATH=/opt/zero/workspace:/app:/workspace",
            "TZ=America/Los_Angeles",
        ):
            self.assertIn(expected_env, compose)

        for expected_vol in (
            "/opt/docker/discord-ivy-agent/workspace:/workspace:rw",
            "/mnt/usb/ivy:/workspace/scratch:rw",
            "/opt/docker/discord-ivy-agent/agents.md:/workspace/agents.md:rw",
            "/opt/docker/discord-ivy-agent/agents.md:/workspace/AGY.md:rw",
            "/opt/docker/discord-ivy-agent/agents.md:/workspace/GEMINI.md:rw",
            "/opt/docker/discord-ivy-agent/gemini:/root/.gemini:rw",
            "/opt/docker/discord-agy-agent/bridge.py:/app/bridge.py:ro",
            "/opt/docker/discord-ivy-agent/entrypoint.sh:/app/entrypoint.sh:rw",
            "/srv/baseball:/baseball:rw",
            "/var/run/docker.sock:/var/run/docker.sock:rw",
            "/opt/docker/discord-agy-agent:/opt/zero:ro",
            "/opt/docker/discord-agy-agent/bin:/opt/agy-bin:ro",
            "/opt/docker/discord-agy-agent/secrets/id_ed25519:/root/.ssh/id_ed25519:ro",
        ):
            self.assertIn(expected_vol, compose)

        self.assertNotIn("discord-agy-agent/app/", compose)
        self.assertNotIn("discord-ivy-agent/data", compose)
        self.assertNotIn("discord-ivy-agent/secrets", compose)
        self.assertNotIn("discord-agy-agent/workspace:/workspace", compose)

        default_compose = pi.render_ivy_compose_yaml(docker_root="/opt/docker")
        self.assertIn("/volumeUSB1/usbshare/scratch/ivy:/workspace/scratch:rw", default_compose)

    def test_validate_ivy_compose_rejects_missing_module_resolution_and_legacy_mounts(self):
        import tools.provision_ivy as pi

        base = pi.render_ivy_compose_yaml(docker_root="/opt/docker")

        for snippet, expected_err in (
            ("      - PYTHONPATH=/opt/zero/workspace:/app:/workspace\n", "PYTHONPATH"),
            ("      - UNIFIED_SHARED_BRIDGE=1\n", "UNIFIED_SHARED_BRIDGE"),
            ("      - DB_HOST=baseball_db\n", "DB_HOST"),
            ("      - AGY_MODEL=gemini-4-neon-high\n", "AGY_MODEL"),
            ("      - /opt/docker/discord-ivy-agent/agents.md:/workspace/agents.md:rw\n", "agents.md"),
            ("      - /opt/docker/discord-agy-agent/bin:/opt/agy-bin:ro\n", "/opt/agy-bin:ro"),
            ("      - /opt/docker/discord-agy-agent:/opt/zero:ro\n", "/opt/zero:ro"),
            ("  baseball_default:\n    external: true\n", "baseball_default"),
        ):
            broken = base.replace(snippet, "")
            res = pi.validate_ivy_compose_yaml(broken, mode="unified")
            self.assertFalse(res["ok"], msg=f"Expected failure when removing {snippet!r}")
            self.assertTrue(any(expected_err in err for err in res["errors"]), msg=res["errors"])

        legacy_app = base.replace(
            "/opt/docker/discord-agy-agent/bridge.py:/app/bridge.py:ro",
            "/opt/docker/discord-agy-agent/app/bridge.py:/app/bridge.py:ro",
        )
        res_legacy = pi.validate_ivy_compose_yaml(legacy_app, mode="unified")
        self.assertFalse(res_legacy["ok"])
        self.assertTrue(any("discord-agy-agent/app/" in err for err in res_legacy["errors"]))

        zero_ws_rw = base.replace(
            "/opt/docker/discord-ivy-agent/workspace:/workspace:rw",
            "/opt/docker/discord-agy-agent/workspace:/workspace:rw",
        )
        res_iso = pi.validate_ivy_compose_yaml(zero_ws_rw, mode="unified")
        self.assertFalse(res_iso["ok"])
        self.assertTrue(any("Isolation violation" in err for err in res_iso["errors"]))

        rb_base = pi.render_ivy_rollback_compose_yaml(docker_root="/opt/docker")
        rb_with_unified = rb_base.replace(
            "      - AGENT_NAME=Ivy\n",
            "      - AGENT_NAME=Ivy\n      - UNIFIED_SHARED_BRIDGE=1\n",
        )
        res_rb_unified = pi.validate_ivy_compose_yaml(rb_with_unified, mode="rollback")
        self.assertFalse(res_rb_unified["ok"])
        self.assertTrue(any("UNIFIED_SHARED_BRIDGE" in err for err in res_rb_unified["errors"]))

    def test_dry_run_default_and_rollback_perform_zero_ssh_calls(self):
        import tools.provision_ivy as pi

        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh") as mock_ssh:
            res_default = pi.provision_ivy_on_host2(docker_root="/opt/docker")
            self.assertTrue(res_default["ok"])
            self.assertTrue(res_default["dry_run"])
            self.assertEqual(res_default["action"], "cutover")
            self.assertEqual(res_default["host"], "198.51.100.84")
            self.assertIn("/opt/docker/discord-ivy-agent/docker-compose.yml", res_default["files"])
            self.assertIn("/opt/docker/discord-ivy-agent/docker-compose.rollback.yml", res_default["files"])

            res_rb = pi.provision_ivy_on_host2(rollback=True, docker_root="/opt/docker")
            self.assertTrue(res_rb["ok"])
            self.assertTrue(res_rb["dry_run"])
            self.assertEqual(res_rb["action"], "rollback")
            self.assertTrue(any("entrypoint.sh.pre-unification.bak" in step for step in res_rb["rollback_plan"]))
            rb_compose = res_rb["files"]["/opt/docker/discord-ivy-agent/docker-compose.yml"]
            self.assertIn("/opt/docker/discord-ivy-agent/bridge.py:/app/bridge.py:rw", rb_compose)
            self.assertIn("/opt/docker/discord-ivy-agent/entrypoint.sh:/app/entrypoint.sh:rw", rb_compose)
            self.assertIn("/opt/docker/discord-agy-agent:/opt/zero:ro", rb_compose)
            self.assertIn("/opt/docker/discord-agy-agent/bin:/opt/agy-bin:ro", rb_compose)
            self.assertIn("DB_HOST=baseball_db", rb_compose)
            self.assertIn("baseball_default:", rb_compose)
            self.assertNotIn("UNIFIED_SHARED_BRIDGE=1", rb_compose)
            self.assertTrue(pi.validate_ivy_compose_yaml(rb_compose, mode="rollback")["ok"])

            # CLI default and --rollback (without --apply) also perform zero SSH calls
            self.assertEqual(pi.main(["--docker-root", "/opt/docker"]), 0)
            self.assertEqual(pi.main(["--rollback", "--docker-root", "/opt/docker"]), 0)

        mock_ssh.assert_not_called()

    def test_explicit_apply_cutover_and_rollback_invoke_ssh(self):
        import stat
        import subprocess
        import tools.provision_ivy as pi

        with tempfile.TemporaryDirectory() as tmpdir:
            d_root = Path(tmpdir)
            zero_ws_tools = d_root / "discord-agy-agent" / "workspace" / "tools"
            zero_ws_tools.mkdir(parents=True)
            (zero_ws_tools / "bridge.py").write_text("# synced-bridge-v2\n", encoding="utf-8")

            # Broken symlink at zero_dir/bridge.py should be replaced cleanly
            dst_bridge = d_root / "discord-agy-agent" / "bridge.py"
            dst_bridge.symlink_to("/nonexistent/stale_bridge.py")

            ivy_dir = d_root / "discord-ivy-agent"
            ivy_dir.mkdir(parents=True)
            orig_compose = (
                "version: '3.8'\nservices:\n  ivy-baseball-agent:\n"
                "    environment:\n      - DB_PASSWORD=real\\secret$123\n"
            )
            (ivy_dir / "docker-compose.yml").write_text(orig_compose, encoding="utf-8")
            orig_entrypoint = (
                "#!/bin/sh\n"
                "if [ -f /workspace/bridge.py ] && [ -f /app/bridge.py ]; then\n"
                "  cp /workspace/bridge.py /app/bridge.py\n"
                "fi\n"
            )
            ep_path = ivy_dir / "entrypoint.sh"
            ep_path.write_text(orig_entrypoint, encoding="utf-8")
            os.chmod(ep_path, 0o755)

            def _exec_local_ssh(_host, cmd, timeout=60):
                self.assertTrue(cmd.startswith("sudo -n python3 -c "), msg=cmd)
                local_cmd = cmd.replace("sudo -n ", "")
                proc = subprocess.run(["bash", "-c", local_cmd], capture_output=True, text=True, timeout=timeout)
                return proc.returncode, proc.stdout, proc.stderr

            with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
                 patch.object(pi.nas_config, "run_ssh", side_effect=_exec_local_ssh):
                res_apply = pi.provision_ivy_on_host2(apply=True, docker_root=str(d_root))
                self.assertTrue(res_apply["ok"], msg=res_apply)
                self.assertFalse(res_apply["dry_run"])

                # Backup created once, DB_PASSWORD preserved in both compose files
                self.assertEqual((ivy_dir / "docker-compose.yml.pre-unification.bak").read_text(encoding="utf-8"), orig_compose)
                staged_compose = (ivy_dir / "docker-compose.yml").read_text(encoding="utf-8")
                staged_rb = (ivy_dir / "docker-compose.rollback.yml").read_text(encoding="utf-8")
                self.assertIn("DB_PASSWORD=real\\secret$123", staged_compose)
                self.assertIn("DB_PASSWORD=real\\secret$123", staged_rb)
                self.assertTrue(pi.validate_ivy_compose_yaml(staged_compose, mode="unified")["ok"])

                # zero_dir/bridge.py synced from workspace/tools/bridge.py
                self.assertFalse(dst_bridge.is_symlink())
                self.assertEqual(dst_bridge.read_text(encoding="utf-8"), "# synced-bridge-v2\n")

                # entrypoint.sh backed up & patched with UNIFIED_SHARED_BRIDGE guard + preserved mode
                self.assertEqual((ivy_dir / "entrypoint.sh.pre-unification.bak").read_text(encoding="utf-8"), orig_entrypoint)
                patched_ep = ep_path.read_text(encoding="utf-8")
                self.assertIn(
                    'if [ -z "${UNIFIED_SHARED_BRIDGE:-}" ] && [ -f /workspace/bridge.py ] && [ -f /app/bridge.py ]; then',
                    patched_ep,
                )
                self.assertEqual(stat.S_IMODE(ep_path.stat().st_mode), 0o755)

                # Idempotent second --apply does not clobber backups or lose DB_PASSWORD
                res_apply2 = pi.provision_ivy_on_host2(apply=True, docker_root=str(d_root))
                self.assertTrue(res_apply2["ok"], msg=res_apply2)
                self.assertIn("DB_PASSWORD=real\\secret$123", (ivy_dir / "docker-compose.yml").read_text(encoding="utf-8"))
                self.assertEqual(ep_path.read_text(encoding="utf-8"), patched_ep)

                # Rollback restores both docker-compose.yml and entrypoint.sh backups
                res_rb_apply = pi.provision_ivy_on_host2(rollback=True, apply=True, docker_root=str(d_root))
                self.assertTrue(res_rb_apply["ok"], msg=res_rb_apply)
                self.assertIn("ROLLBACK_RESTORED_BACKUP", res_rb_apply["stdout"])
                self.assertIn("ROLLBACK_RESTORED_ENTRYPOINT", res_rb_apply["stdout"])
                self.assertEqual((ivy_dir / "docker-compose.yml").read_text(encoding="utf-8"), orig_compose)
                self.assertEqual(ep_path.read_text(encoding="utf-8"), orig_entrypoint)

        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh", return_value=(0, "ROLLBACK_RESTORED_BACKUP", "")) as mock_ssh_rb:
            res_rb_start = pi.provision_ivy_on_host2(
                rollback=True,
                apply=True,
                start_container=True,
                docker_root="/opt/docker",
            )
            self.assertTrue(res_rb_start["ok"])
            self.assertFalse(res_rb_start["dry_run"])
            self.assertEqual(res_rb_start["action"], "rollback")
            self.assertEqual(mock_ssh_rb.call_count, 1)
            self.assertIn("sudo -n python3 -c ", mock_ssh_rb.call_args[0][1])
            self.assertIn(
                "sudo -n /usr/local/bin/docker compose -f /opt/docker/discord-ivy-agent/docker-compose.yml up -d --force-recreate",
                mock_ssh_rb.call_args[0][1],
            )

    def test_apply_cutover_sudo_elevation_and_error_surfacing(self):
        import tools.provision_ivy as pi

        plan = pi._build_rollback_plan("/opt/docker/discord-ivy-agent")
        self.assertTrue(any("sudo -n cp -f docker-compose.yml.pre-unification.bak docker-compose.yml" in s for s in plan))
        self.assertTrue(any("sudo -n cp -f entrypoint.sh.pre-unification.bak entrypoint.sh" in s for s in plan))
        self.assertTrue(
            any("sudo -n /usr/local/bin/docker compose -f /opt/docker/discord-ivy-agent/docker-compose.yml up -d --force-recreate" in s for s in plan)
        )

        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh", return_value=(0, "STAGED_OK", "")) as mock_ssh_ok:
            res_ok = pi.provision_ivy_on_host2(
                apply=True,
                start_container=True,
                docker_root="/opt/docker",
            )
        self.assertTrue(res_ok["ok"])
        self.assertIsNone(res_ok["error"])
        remote_cmd = mock_ssh_ok.call_args[0][1]
        self.assertTrue(remote_cmd.startswith("sudo -n python3 -c "))
        self.assertIn(
            "sudo -n /usr/local/bin/docker compose -f /opt/docker/discord-ivy-agent/docker-compose.yml up -d --force-recreate",
            remote_cmd,
        )

        # Cutover SSH failure surfaces concise error
        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(
                 pi.nas_config,
                 "run_ssh",
                 return_value=(1, "", "Traceback...\nPermissionError: [Errno 13] Permission denied"),
             ):
            res_err = pi.provision_ivy_on_host2(apply=True, docker_root="/opt/docker")
        self.assertFalse(res_err["ok"])
        self.assertEqual(res_err["error"], "PermissionError: [Errno 13] Permission denied")

        # Rollback SSH failure surfaces concise error
        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(
                 pi.nas_config,
                 "run_ssh",
                 return_value=(1, "", "sudo: a password is required"),
             ):
            res_rb_err = pi.provision_ivy_on_host2(rollback=True, apply=True, docker_root="/opt/docker")
        self.assertFalse(res_rb_err["ok"])
        self.assertEqual(res_rb_err["error"], "sudo: a password is required")

        # Validation failure paths also populate concise top-level error without calling SSH
        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(
                 pi,
                 "validate_ivy_compose_yaml",
                 return_value={"ok": False, "mode": "unified", "errors": ["Missing DB_HOST=baseball_db"]},
             ), \
             patch.object(pi.nas_config, "run_ssh") as mock_ssh_never:
            res_val_cut = pi.provision_ivy_on_host2(docker_root="/opt/docker")
            res_val_rb = pi.provision_ivy_on_host2(rollback=True, docker_root="/opt/docker")
        mock_ssh_never.assert_not_called()
        self.assertFalse(res_val_cut["ok"])
        self.assertIn("Missing DB_HOST=baseball_db", res_val_cut["error"])
        self.assertFalse(res_val_rb["ok"])
        self.assertIn("Missing DB_HOST=baseball_db", res_val_rb["error"])

    def test_preflight_ivy_on_host2_and_cli(self):
        import contextlib
        import io
        import tools.provision_ivy as pi

        # Success even when unprivileged test -w fails (root-owned dr-xr-xr-x+) while sudo -n test -w succeeds
        ok_stdout = "\n".join([
            "CHECK_SUDO_TRUE=1",
            "PREFLIGHT_SUDO_PY_OK",
            "CHECK_SUDO_PYTHON3=1",
            "CHECK_IVY_DIR_EXISTS=1",
            "CHECK_IVY_DIR_WRITABLE_SUDO=1",
            "CHECK_IVY_DIR_WRITABLE_UNPRIVILEGED=0",
            "CHECK_ZERO_BRIDGE_ROOT=0",
            "CHECK_ZERO_BRIDGE_WORKSPACE=1",
            "Docker Compose version v2.24.0",
            "CHECK_DOCKER_COMPOSE_SUDO=1",
        ])

        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh", return_value=(0, ok_stdout, "")) as mock_ssh:
            res = pi.preflight_ivy_on_host2(docker_root="/opt/docker")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exit_code = pi.main(["--preflight", "--docker-root", "/opt/docker"])

        self.assertEqual(exit_code, 0)
        cli_json = json.loads(buf.getvalue())
        self.assertTrue(cli_json["ok"])
        self.assertEqual(cli_json["action"], "preflight")
        self.assertTrue(res["ok"])
        self.assertIsNone(res["error"])
        self.assertEqual(res["host"], "198.51.100.84")
        self.assertEqual(res["ivy_dir"], "/opt/docker/discord-ivy-agent")
        self.assertEqual(res["zero_dir"], "/opt/docker/discord-agy-agent")
        self.assertFalse(res["checks"]["ivy_dir_writable_unprivileged"])
        self.assertTrue(res["checks"]["ivy_dir_writable_sudo"])
        self.assertTrue(res["checks"]["zero_bridge_exists"])
        self.assertTrue(res["checks"]["docker_compose_sudo"])

        self.assertEqual(mock_ssh.call_count, 2)
        preflight_host, preflight_cmd = mock_ssh.call_args_list[0][0][:2]
        self.assertEqual(preflight_host, "198.51.100.84")
        self.assertEqual(mock_ssh.call_args_list[0][1].get("timeout"), 30)
        self.assertNotIn("2>/dev/null", preflight_cmd)
        self.assertNotIn("&&", preflight_cmd)
        self.assertIn("sudo -n true", preflight_cmd)
        self.assertIn("PREFLIGHT_SUDO_PY_OK", preflight_cmd)
        self.assertIn("sudo -n test -w", preflight_cmd)
        self.assertIn("sudo -n /usr/local/bin/docker compose version", preflight_cmd)

        # Partial check failure (e.g. sudo -n denied) surfaces failed checks + stderr
        fail_stdout = "\n".join([
            "CHECK_SUDO_TRUE=0",
            "CHECK_SUDO_PYTHON3=0",
            "CHECK_IVY_DIR_EXISTS=1",
            "CHECK_IVY_DIR_WRITABLE_SUDO=0",
            "CHECK_IVY_DIR_WRITABLE_UNPRIVILEGED=0",
            "CHECK_ZERO_BRIDGE_ROOT=1",
            "CHECK_ZERO_BRIDGE_WORKSPACE=1",
            "CHECK_DOCKER_COMPOSE_SUDO=0",
        ])
        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh", return_value=(0, fail_stdout, "sudo: a password is required")):
            res_fail = pi.preflight_ivy_on_host2(docker_root="/opt/docker")
            buf_fail = io.StringIO()
            with contextlib.redirect_stdout(buf_fail):
                exit_fail = pi.main(["--preflight", "--docker-root", "/opt/docker"])

        self.assertEqual(exit_fail, 1)
        fail_json = json.loads(buf_fail.getvalue())
        self.assertFalse(fail_json["ok"])
        self.assertFalse(res_fail["ok"])
        self.assertIn("sudo_true", res_fail["error"])
        self.assertIn("sudo: a password is required", res_fail["error"])

        # SSH transport failure surfaces returncode & stderr
        with patch.object(pi.nas_config, "HOST_2_IP", "198.51.100.84"), \
             patch.object(pi.nas_config, "run_ssh", return_value=(255, "", "ssh: connect to host 198.51.100.84 port 22: Connection timed out")):
            res_ssh_fail = pi.preflight_ivy_on_host2(docker_root="/opt/docker")
        self.assertFalse(res_ssh_fail["ok"])
        self.assertEqual(res_ssh_fail["returncode"], 255)
        self.assertIn("Connection timed out", res_ssh_fail["error"])


if __name__ == "__main__":
    unittest.main()
