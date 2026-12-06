"""Regression test suite verifying elimination of hardcoded rules across tools and sidecars."""

import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT in sys.path:
    sys.path.remove(REPO_ROOT)
sys.path.insert(0, REPO_ROOT)
if "/workspace" not in sys.path:
    sys.path.append("/workspace")

PT = ZoneInfo("America/Los_Angeles")

class TestHardcodedRuleFixes(unittest.TestCase):

    def test_classifier_directive_prefilter_bypass(self):
        """Verify short engineering directives bypass the < 4 words prefilter."""
        from tools.classifier import score_relevance

        # Mock subprocess.run inside score_relevance to return 0.90
        with patch("subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.stdout = "Score: 0.90"
            mock_run.return_value = mock_proc

            # Directives under 4 words without '?' should proceed to model scoring
            score_ship = score_relevance("ship it")
            self.assertEqual(score_ship, 0.90)

            score_tests = score_relevance("run tests")
            self.assertEqual(score_tests, 0.90)

            score_push = score_relevance("push the branch")
            self.assertEqual(score_push, 0.90)

            score_go = score_relevance("go ahead")
            self.assertEqual(score_go, 0.90)

        # Casual short chatter should still drop at pre-filter without model call
        with patch("subprocess.run") as mock_run:
            score_chatter = score_relevance("lol haha")
            self.assertEqual(score_chatter, 0.0)
            mock_run.assert_not_called()

        # Hyphenated technical terms ('zero-leakage', 'zero-trust') must not false-trigger 1.0 mention fast-path
        with patch("subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.stdout = "0.15"
            mock_run.return_value = mock_proc
            score_tech = score_relevance("We verified zero-leakage and zero-trust in the build")
            self.assertEqual(score_tech, 0.15)

        # Short natural replies when Zero spoke recently bypass the <4 word drop and pass recent_context
        with patch("subprocess.run") as mock_run:
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.stdout = "0.92"
            mock_run.return_value = mock_proc
            score_followup = score_relevance(
                "44057 is it",
                author="Ryan",
                recent_context="Zero (15s ago): Drop the port here.",
                zero_spoke_recently=True,
            )
            self.assertEqual(score_followup, 0.92)
            called_cmd = mock_run.call_args[0][0]
            self.assertTrue(any("[Recent Room Context]" in arg for arg in called_cmd))

        # Explicit peer targeting drops at pre-filter without model call
        with patch("subprocess.run") as mock_run:
            score_aerial_tag = score_relevance(
                "<@1542035925603713086> can you take this up?",
                author="Arcane",
            )
            self.assertEqual(score_aerial_tag, 0.0)
            mock_run.assert_not_called()

            score_aerial_vocative = score_relevance(
                "Hey Aerial, what is next on our list?",
                author="Arcane",
            )
            self.assertEqual(score_aerial_vocative, 0.0)
            mock_run.assert_not_called()

        from tools.classifier import WarmClassifierDaemon
        self.assertEqual(WarmClassifierDaemon().max_turns, 8)

    def test_thread_titling_rate_limit_collision_removed(self):
        """Verify keyword-table domain hijacking is completely removed from generate_concise_thread_title."""
        from tools import bridge_formatting
        from tools.bridge_formatting import generate_concise_thread_title

        self.assertFalse(hasattr(bridge_formatting, "_THREAD_TITLE_DOMAIN_RULES"))

        title_429 = generate_concise_thread_title("We are hitting a 429 error on the Discord gateway")
        self.assertNotIn("Arr Media Indexer", title_429)
        self.assertEqual(title_429, "Hitting 429 Error on Discord Gateway")

        title_rate = generate_concise_thread_title("Investigate rate limit policies for the Gemini API")
        self.assertNotIn("Arr Media Indexer", title_rate)
        self.assertEqual(title_rate, "Investigate Rate Limit Policies for Gemini API")

        # Sonarr prompts derive directly from the prompt rather than a canned domain rule
        title_sonarr = generate_concise_thread_title("Check sonarr logs for download failures")
        self.assertNotIn("Arr Media Indexer", title_sonarr)
        self.assertEqual(title_sonarr, "Check Sonarr Logs for Download Failures")

        # Explicit regressions against unanchored substring collisions and Discord ID leaks
        cases = [
            (
                "Audit system resources across Host 2 containers",
                "Google Messages RCS",
                "Audit System Resources Across Host 2",
            ),
            (
                "Verify telemetry sources in the weekly digest",
                "Google Messages RCS",
                "Verify Telemetry Sources in Weekly Digest",
            ),
            (
                "Check SQLite timestamps for missed cron alerts",
                "Plex Media Server",
                "Check SQLite Timestamps for Missed Cron Alerts",
            ),
            (
                "Refactor baseball box score parser in <#1548196929308065893>",
                "Big Board Scraping",
                "Refactor Baseball Box Score Parser",
            ),
            (
                "Inspect worker restart backoff after OOM failure",
                "Bridge Lifecycle",
                "Inspect Worker Restart Backoff After OOM",
            ),
            (
                "Benchmark sqlite compaction on V2 checklist store",
                "Rolling Memory Architecture",
                "Benchmark Sqlite Compaction on V2 Checklist Store",
            ),
        ]
        for prompt_text, forbidden_canned, expected in cases:
            out = generate_concise_thread_title(prompt_text)
            self.assertNotIn(forbidden_canned, out)
            self.assertNotIn("1548196929308065893", out)
            self.assertLessEqual(len(out), 60)
            self.assertEqual(out, expected)

    def test_couple_display_formatting_clean(self):
        """Verify format_couple_display_name works cleanly without name exclusions."""
        from tools.core_friends_reminder import format_couple_display_name

        p1 = {"Name": "Bob Smith", "Notes & Connections": "Married to Alice Smith"}
        p2 = {"Name": "Alice Smith", "Notes & Connections": "Married to Bob Smith"}
        combined = format_couple_display_name(p1, p2)
        self.assertEqual(combined, "Bob & Alice Smith")

        # Couple with different last names
        p3 = {"Name": "Charlie Brown"}
        p4 = {"Name": "Lucy Van Pelt"}
        combined_diff = format_couple_display_name(p3, p4)
        self.assertEqual(combined_diff, "Charlie Brown & Lucy Van Pelt")

    def test_market_standup_dynamic_agenda(self):
        """Verify market standup generates dynamic agendas from state."""
        from tools.market_standup import synthesize_standing_agenda

        state = {
            "open_prs": [
                {"number": 2, "title": "docs: wire specification", "author": {"login": "ryan"}}
            ],
            "recent_commits": [
                "`2d8f19f` Merge pull request #1 from amos/ledger-schema (Ryan)"
            ]
        }
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = Exception("offline")
            agenda = synthesize_standing_agenda(state)
            self.assertIn("PR #2: docs: wire specification", agenda)
            self.assertNotIn("Amos — Ledger DDL & SQLite genesis state", agenda)

    def test_weekly_digest_dynamic_reminders_and_cashflow(self):
        """Verify weekly digest queries dynamic sources without hardcoded lists or bills, including birthdays."""
        from tools.weekly_digest import (
            get_recent_cashflow_rows,
            get_upcoming_reminders_and_renewals,
        )

        now = datetime(2026, 9, 3, 10, 0, tzinfo=PT)
        renewals = get_upcoming_reminders_and_renewals(now, days=30)
        self.assertTrue(len(renewals) > 0)
        self.assertTrue(any("SmartThings" in r for r in renewals))
        self.assertTrue(any("Kara Brock" in r or "Bob Brock" in r or "Dominijanni" in r for r in renewals))
        self.assertFalse(any("AT&T Fiber" in r for r in renewals))
        self.assertFalse(any("Kia EV9" in r for r in renewals))

        rows = get_recent_cashflow_rows()
        self.assertTrue(len(rows) >= 3)
        self.assertIn("Item           Amount   Trend ", rows[0])

    @patch("tools.weekly_digest.calendar_list_events")
    def test_weekly_digest_week_ahead_radar(self, mock_cal):
        """Verify weekly digest queries and filters 7-day week ahead radar events, excluding Roy Cloud and Emily."""
        import json

        from tools.weekly_digest import get_week_ahead_events

        mock_cal.return_value = json.dumps({
            "ok": True,
            "events": [
                {"summary": "Labor Day - RCSD Holiday", "start": "2026-09-07", "end": "2026-09-08"},
                {"summary": "Rosie dropoff", "start": "2026-09-07T08:05:00-07:00", "end": "2026-09-07T08:10:00-07:00"},
                {"summary": "Rosie gymnastics", "start": "2026-09-07T17:00:00-07:00", "end": "2026-09-07T18:00:00-07:00"},
                {"summary": "Isaac pickup", "start": "2026-09-07T17:25:00-07:00", "end": "2026-09-07T17:35:00-07:00"},
                {"summary": "Costco Delivery (Order 1311502321)", "start": "2026-09-08T16:00:00-07:00", "end": "2026-09-08T18:00:00-07:00"},
                {"summary": "Iready begins", "start": "2026-08-24", "end": "2026-09-12"},
                {"summary": "Minimum Day Dismissal", "calendar": "Roy Cloud", "start": "2026-09-10", "end": "2026-09-11"},
                {"summary": "pay bills", "calendar": "Emily", "start": "2026-09-07", "end": "2026-09-08"},
                {"summary": "Rafaela classes begin", "start": "2026-09-07", "end": "2026-09-08"},
                {"summary": "Rafaela class", "start": "2026-09-07T17:15:00-07:00", "end": "2026-09-07T18:15:00-07:00"},
                {"summary": "Isaac-Rafaela", "start": "2026-09-07T08:00:00-07:00", "end": "2026-09-07T08:05:00-07:00"},
            ]
        })

        now = datetime(2026, 9, 6, 20, 0, tzinfo=PT)
        events = get_week_ahead_events(now)
        self.assertTrue(any("Labor Day" in e for e in events))
        self.assertTrue(any("Costco Delivery" in e for e in events))
        self.assertTrue(any("Rosie gymnastics" in e for e in events))
        self.assertFalse(any("Rosie dropoff" in e for e in events))
        self.assertFalse(any("Isaac pickup" in e for e in events))
        self.assertFalse(any("Iready begins" in e for e in events))
        self.assertFalse(any("Minimum Day Dismissal" in e for e in events))
        self.assertFalse(any("pay bills" in e for e in events))
        self.assertFalse(any("Rafaela classes begin" in e for e in events))
        self.assertFalse(any("Rafaela class" in e for e in events))
        self.assertFalse(any("Isaac-Rafaela" in e for e in events))

    def test_sidecars_email_triage_dynamic(self):
        """Verify nightly triage parses dates and synthesizes impact/action bullets without verbatim snippet dumps."""
        from tools.sidecars import _triage_unread_emails

        test_emails = [
            {
                "from": "Dental Clinic <reception@dental.com>",
                "subject": "Appointment Confirmation",
                "snippet": "Your cleaning is reserved for 10:30 AM on Friday, Oct 2 with Dr. Lee."
            },
            {
                "from": "CVS <shop@mynotifications.cvs.com>",
                "subject": "Reminder, your order is ready for store pickup!",
                "body_excerpt": "We still have your pickup order, Ryan. Order Number: 766140857 Items for pickup at Store #9690."
            },
            {
                "from": "Lauren Saxelby <laurens@wearepcc.com>",
                "subject": "Pumpkins and Pancakes | Enrollment Confirmation",
                "body_excerpt": "Hi Ryan! Thank you for signing up for Pumpkins and Pancakes! When you arrive at the front desk on Saturday, October 17th from 10:00am-1:00pm, please be prepared to pay your entry fees ($25 per person)."
            },
            {
                "from": "Morning Brew <crew@morningbrew.com>",
                "subject": "Daily Tech Digest",
                "snippet": "Here is what happened in tech today."
            }
        ]
        cal, prio, news, _trans = _triage_unread_emails(test_emails)
        self.assertTrue(any("10:30 AM" in c for c in cal))
        self.assertTrue(any("Morning Brew" in n for n in news))
        self.assertTrue(any("#766140857" in p and "ready" in p for p in prio))
        self.assertTrue(any("$25 per person" in p and "Pumpkins and Pancakes" in p for p in prio))

    def test_session_summarizer_dynamic_milestones(self):
        """Verify session summarizer extracts dynamic milestones rather than static strings."""
        from tools.session_summarizer import synthesize_session_milestones

        dialogue = [
            {"speaker": "Ryan", "content": "Let's fix the classifier prefilter bug."},
            {"speaker": "Zero", "content": "Fixed and verified classifier prefilter bypass."}
        ]
        with patch("subprocess.Popen", side_effect=OSError("offline fallback")):
            ms, _dr, _ed = synthesize_session_milestones(dialogue, "test_session")
        self.assertIn("classifier prefilter", ms.lower())
        self.assertNotIn("Google Takeout & Profile: Deep synthesis completed", ms)

    def test_session_summarizer_non_ryan_directive_fallback(self):
        """Verify session summarizer extracts directives from non-Ryan speakers in fallback."""
        from tools.session_summarizer import synthesize_session_milestones
        dialogue = [
            {"speaker": "Alex", "content": "Can we benchmark the new SQLite query performance?"},
            {"speaker": "Zero", "content": "Benchmarked at 0.42ms average latency."}
        ]
        with patch("subprocess.Popen", side_effect=OSError("offline fallback")):
            _ms, dr, _ed = synthesize_session_milestones(dialogue, "crab_cavern_test")
        self.assertIn("benchmark", dr.lower())

    def test_declarative_dispatch_and_formatter_rules(self):
        """Verify forge.py and bridge_formatting.py declarative dispatch tables and token rules."""
        from tools import bridge_formatting, forge

        if hasattr(forge, "_CLI_CMD_HANDLERS"):
            for cmd_key in ("enqueue", "status", "stage-decision", "reconcile", "_build_worker", "_job_worker", "job"):
                self.assertIn(cmd_key, forge._CLI_CMD_HANDLERS)
        if hasattr(forge, "_CLI_JOB_HANDLERS"):
            for job_key in ("start", "status", "list", "cancel", "logs"):
                self.assertIn(job_key, forge._CLI_JOB_HANDLERS)
        if hasattr(forge, "_DECISION_HANDLERS"):
            for h_key in ("shell", "send_mail", "docker_compose", "gh_merge", "bridge_reload", "file_delete", "forge_enqueue"):
                self.assertIn(h_key, forge._DECISION_HANDLERS)

        formatted = bridge_formatting.format_for_discord("> [!WARNING]\n> Check `<b>code</b>` and <b>bold</b>\n- **1. First:** item")
        self.assertIn("> ⚠️ **Warning:**", formatted)
        self.assertIn("`<b>code</b>`", formatted)
        self.assertIn("**bold**", formatted)
        self.assertIn("- **First:** item", formatted)

    def test_ambient_bot_skip(self):
        """Verify route_external_message skips score_relevance for untagged peer bot messages."""
        import asyncio

        from tools.bridge_ambient import route_external_message

        rules = {
            "ambient_classifier_enabled": True,
            "ambient_relevance_threshold": 0.80,
            "channel_tag_requirements": {},
        }

        bot = MagicMock()
        bot.user.id = 1542285964213358633
        home_queue = asyncio.Queue()
        ext_queue = asyncio.Queue()

        # Case 1: Untagged peer bot message -> score_relevance skipped (0 tokens)
        bot_msg = MagicMock()
        bot_msg.guild.id = 1534436119888793740
        bot_msg.id = 1001
        bot_msg.author.id = 2002
        bot_msg.author.bot = True
        bot_msg.channel.id = 1534452820995080192
        bot_msg.channel.name = "lounge"
        bot_msg.content = "Here is the summary of our deployment status across nodes."
        bot_msg.attachments = []
        bot_msg.reference = None
        bot_msg.role_mentions = []
        bot_msg.mentions = []

        with patch("tools.bridge_ambient.is_brock_guild", return_value=False), \
             patch("tools.classifier.score_relevance") as mock_score:
            handled = asyncio.run(
                route_external_message(
                    bot_msg, bot, bot_msg.content, "AmosBot", home_queue, ext_queue, rules=rules
                )
            )
            self.assertTrue(handled)
            mock_score.assert_not_called()
            self.assertTrue(home_queue.empty())
            self.assertTrue(ext_queue.empty())

        # Case 2: Peer bot message with optional handoff envelope -> does not skip score_relevance
        bot_msg_handoff = MagicMock()
        bot_msg_handoff.guild.id = 1534436119888793740
        bot_msg_handoff.id = 1002
        bot_msg_handoff.author.id = 2003
        bot_msg_handoff.author.bot = True
        bot_msg_handoff.channel.id = 1534452820995080193  # Different channel to avoid 4s cooldown
        bot_msg_handoff.channel.name = "lounge"
        bot_msg_handoff.content = '```handoff\n{"reply": "optional", "floor": "open"}\n```\nTopic is open for input.'
        bot_msg_handoff.attachments = []
        bot_msg_handoff.reference = None
        bot_msg_handoff.role_mentions = []
        bot_msg_handoff.mentions = []

        with patch("tools.bridge_ambient.is_brock_guild", return_value=False), \
             patch("tools.classifier.score_relevance", return_value=0.20) as mock_score, \
             patch("tools.classifier.pop_last_reaction", return_value=None):
            handled = asyncio.run(
                route_external_message(
                    bot_msg_handoff, bot, bot_msg_handoff.content, "AmosBot", home_queue, ext_queue, rules=rules
                )
            )
            self.assertTrue(handled)
            mock_score.assert_called_once()

        # Case 3: Human untagged message -> does not skip score_relevance
        human_msg = MagicMock()
        human_msg.guild.id = 1534436119888793740
        human_msg.id = 1003
        human_msg.author.id = 3003
        human_msg.author.bot = False
        human_msg.channel.id = 1534452820995080194
        human_msg.channel.name = "lounge"
        human_msg.content = "What do people think about the performance update?"
        human_msg.attachments = []
        human_msg.reference = None
        human_msg.role_mentions = []
        human_msg.mentions = []

        with patch("tools.bridge_ambient.is_brock_guild", return_value=False), \
             patch("tools.classifier.score_relevance", return_value=0.30) as mock_score, \
             patch("tools.classifier.pop_last_reaction", return_value=None):
            handled = asyncio.run(
                route_external_message(
                    human_msg, bot, human_msg.content, "HumanUser", home_queue, ext_queue, rules=rules
                )
            )
            self.assertTrue(handled)
            mock_score.assert_called_once()


if __name__ == "__main__":
    unittest.main()
