"""
Comprehensive test suite for bridge_formatting.py
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))

from tools.bridge_formatting import (
    AgyStreamParser,
    chunk_text,
    clean_discord_latex,
    convert_markdown_tables,
    dedup_repetitive_patterns,
    extract_agent_response,
    format_agy_error_message,
    format_command_preview,
    format_for_discord,
    generate_concise_thread_title,
    is_internal_cli_leak,
    parse_agy_error,
    scrub_credentials,
    strip_internal_cli_chatter,
    strip_reaction_gifs,
)


class TestBridgeFormatting(unittest.TestCase):

    def test_format_command_preview(self):
        cmd = 'ssh host1.local "docker restart bazarr"'
        res = format_command_preview(cmd)
        self.assertIn("Running", res)
        self.assertIn("docker restart bazarr", res)

        cmd2 = 'python3 /workspace/tools/sidecars.py heartbeat'
        res2 = format_command_preview(cmd2)
        self.assertEqual(res2, 'Running: python3 /workspace/tools/sidecars.py heartbeat...')

    def test_convert_markdown_tables(self):
        table = (
            "| Item | Cost | Status |\n"
            "|---|---|---|\n"
            "| Server 1 | $100 | Online |\n"
            "| Server 2 | $200 | Standby |\n"
        )
        converted = convert_markdown_tables(table)
        self.assertIn("- **Server 1** ($100): Online", converted)
        self.assertIn("- **Server 2** ($200): Standby", converted)

    def test_convert_multi_column_summary_tables(self):
        table = (
            "| Metric | Count | Status | Notes |\n"
            "|---|---|---|---|\n"
            "| **Total Entries** | 67 | — | Full canonical registry |\n"
            "| **HTTP 200 OK** | 67 / 67 | 🟢 100% | Zero dead links, DNS failures, or 404s |\n"
        )
        converted = convert_markdown_tables(table)
        self.assertIn("- **Total Entries** (67): Full canonical registry", converted)
        self.assertIn("- **HTTP 200 OK** (67 / 67): 🟢 100% · Zero dead links, DNS failures, or 404s", converted)

    def test_convert_comparison_markdown_tables(self):
        table = (
            "| Feature | Chest Freezer | Upright Freezer |\n"
            "|---|---|---|\n"
            "| Defrost Type | Manual (-10°F) | Auto (32°F) |\n"
            "| Power Outage | 48+ hours | 12-24 hours |\n"
        )
        converted = convert_markdown_tables(table)
        self.assertIn("- **Defrost Type**:\n  - *Chest Freezer*: Manual (-10°F)\n  - *Upright Freezer*: Auto (32°F)", converted)
        self.assertIn("- **Power Outage**:\n  - *Chest Freezer*: 48+ hours\n  - *Upright Freezer*: 12-24 hours", converted)

    def test_convert_capability_comparison_markdown_tables(self):
        table = (
            "| Capability | Local Home Assistant (`:8766`) | Google Home MCP (`:8770`) |\n"
            "| :--- | :--- | :--- |\n"
            "| **TV / Media Intents** | ⚡ Fast (VLC) | ❌ Restricted |\n"
            "| **Local Latency** | ⚡ Sub-50ms | ☁️ 300ms |\n"
        )
        converted = convert_markdown_tables(table)
        self.assertIn("- **TV / Media Intents**:\n  - *Local Home Assistant (`:8766`)*: ⚡ Fast (VLC)\n  - *Google Home MCP (`:8770`)*: ❌ Restricted", converted)
        self.assertIn("- **Local Latency**:\n  - *Local Home Assistant (`:8766`)*: ⚡ Sub-50ms\n  - *Google Home MCP (`:8770`)*: ☁️ 300ms", converted)

    def test_format_for_discord_bullet_normalization(self):
        text = "• Point 1\n  • Subpoint\n> • Quoted"
        formatted = format_for_discord(text)
        self.assertIn("- Point 1", formatted)
        self.assertIn("  - Subpoint", formatted)
        self.assertIn("> - Quoted", formatted)
        self.assertNotIn("•", formatted)

    def test_format_for_discord_tighten_loose_lists(self):
        text = "- **Header**:\n\n  - Sub 1\n  - Sub 2"
        formatted = format_for_discord(text)
        self.assertIn("- **Header**:\n  - Sub 1\n  - Sub 2", formatted)

    def test_format_for_discord_file_links(self):
        text = "Check [bridge.py](file:///workspace/tools/bridge.py) and [`test.py`](file:///workspace/tools/test.py) and bare file:///workspace/tools/run.py."
        formatted = format_for_discord(text)
        self.assertIn("`bridge.py`", formatted)
        self.assertIn("`test.py`", formatted)
        self.assertIn("`/workspace/tools/run.py`", formatted)
        self.assertNotIn("file://", formatted)

    def test_format_for_discord_hyperlinks(self):
        text = "👉 **[🛒 1-Click Cart](https://amazon.com/afx_item)** and *[Review](https://example.com)*"
        formatted = format_for_discord(text)
        self.assertIn("🛒 [1-Click Cart](<https://amazon.com/afx_item>)", formatted)
        self.assertIn("[Review](<https://example.com>)", formatted)
        self.assertNotIn("**[", formatted)
        self.assertNotIn(")**", formatted)

        # Redundant self-referencing links should collapse to clean bare <url>
        redundant = "Check [http://127.0.0.1:9090/planner](http://127.0.0.1:9090/planner) and [https://foo.com/bar](<https://foo.com/bar/>)"
        formatted_redundant = format_for_discord(redundant)
        self.assertIn("<http://127.0.0.1:9090/planner>", formatted_redundant)
        self.assertIn("<https://foo.com/bar/>", formatted_redundant)
        self.assertNotIn("[http://", formatted_redundant)

    def test_format_for_discord_subagent_boilerplate(self):
        text = "Subagent execution in progress...\nSubagents or tasks are still running. Pausing execution until next message.\nWait for notifications from:\n- task-123\nIf you call a tool now, you will not wait for the task to finish.\n\nActual substantive response."
        formatted = format_for_discord(text)
        self.assertNotIn("Subagent execution in progress", formatted)
        self.assertNotIn("task-123", formatted)
        self.assertEqual(formatted, "Actual substantive response.")

    def test_format_for_discord_github_alerts(self):
        text = "> [!NOTE]\n> This is a note.\n\n> [!WARNING]\n> High load."
        formatted = format_for_discord(text)
        self.assertIn("> ℹ️ **Note:**", formatted)
        self.assertIn("> ⚠️ **Warning:**", formatted)

    def test_format_for_discord_system_message_stripping(self):
        text = "<SYSTEM_MESSAGE>Some system note</SYSTEM_MESSAGE>\n\nUser facing answer."
        formatted = format_for_discord(text)
        self.assertNotIn("<SYSTEM_MESSAGE>", formatted)
        self.assertEqual(formatted, "User facing answer.")

    def test_format_for_discord_strips_no_content_generated_yet(self):
        # Leading sentinel
        text1 = "No content generated yet.\n### 1. Site Liveness\nBoth sites are UP."
        self.assertEqual(format_for_discord(text1), "### 1. Site Liveness\nBoth sites are UP.")

        # Standalone sentinel
        text2 = "No content generated yet."
        self.assertEqual(format_for_discord(text2), "")

        # Multiple repeated sentinels
        text3 = "No content generated yet.\nNo content generated yet.\nActual content."
        self.assertEqual(format_for_discord(text3), "Actual content.")

        # Embedded standalone line
        text4 = "First section.\nNo content generated yet.\nSecond section."
        self.assertEqual(format_for_discord(text4), "First section.\n\nSecond section.")

    def test_extract_agent_response(self):
        raw_stream = (
            '{"event":"init","conversation_id":"c-999"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Checking database..."}}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"view_file","tool_info":{"parameters":{"AbsolutePath":"/workspace/test"}}}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Database check complete."}}\n'
            '{"event":"result","result":{"conversation_id":"c-999","status":"DONE"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertNotIn("Checking database", res)
        self.assertIn("Database check complete.", res)

    def test_extract_agent_response_with_result_concatenation(self):
        # agy concatenates all intermediate turn responses into result.response
        raw_stream = (
            '{"event":"init","conversation_id":"c-999"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Checking database...\\n"}}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"view_file","tool_info":{"parameters":{"AbsolutePath":"/workspace/test"}}}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Database check complete.\\n"}}\n'
            '{"event":"result","result":{"conversation_id":"c-999","status":"DONE","response":"Checking database...\\nDatabase check complete.\\n"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertNotIn("Checking database", res)
        self.assertEqual(res, "Database check complete.")

    def test_extract_agent_response_with_concatenated_placeholder_sentinel(self):
        # agy concatenates internal sentinel into result.response
        raw_stream = (
            '{"event":"init","conversation_id":"c-999"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"No content generated yet.\\n"}}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"view_file","tool_info":{"parameters":{"AbsolutePath":"/workspace/test"}}}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Database check complete.\\n"}}\n'
            '{"event":"result","result":{"conversation_id":"c-999","status":"DONE","response":"No content generated yet.\\nDatabase check complete.\\n"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertNotIn("No content generated yet", res)
        self.assertEqual(res, "Database check complete.")

    def test_extract_agent_response_with_background_task(self):
        # Background task lifecycle: tool -> agent_response wait chatter -> system_message -> final response
        raw_stream = (
            '{"event":"init","conversation_id":"c-ha-scan"}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Scanning vacuum automations in the background...\\n"}}\n'
            '{"event":"step_update","step_update":{"step_type":"system_message"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Here is the full automation audit.\\n"}}\n'
            '{"event":"result","result":{"conversation_id":"c-ha-scan","status":"DONE","response":"Scanning vacuum automations in the background...\\nHere is the full automation audit.\\n"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertNotIn("Scanning vacuum automations in the background", res)
        self.assertEqual(res, "Here is the full automation audit.")

    def test_extract_agent_response_preserves_substantive_response_when_followed_by_no_reply(self):
        raw_stream = (
            '{"event":"init","conversation_id":"c-bench"}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"gemini-3.8-flash-low is our fastest model. Sonnet is heavy."}}\n'
            '{"event":"step_update","step_update":{"step_type":"system_message"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"[NO_REPLY]"}}\n'
            '{"event":"result","result":{"conversation_id":"c-bench","status":"DONE","response":"gemini-3.8-flash-low is our fastest model. Sonnet is heavy.\\n[NO_REPLY]"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertIn("gemini-3.8-flash-low is our fastest model", res)
        self.assertNotIn("[NO_REPLY]", res)

    def test_extract_agent_response_preserves_legitimate_background_text(self):
        # Verify legitimate prose mentioning "in the background" is preserved
        raw_stream = (
            '{"event":"init","conversation_id":"c-legit"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"We run Plex in the background on Host1 to stream media.\\n"}}\n'
            '{"event":"result","result":{"conversation_id":"c-legit","status":"DONE","response":"We run Plex in the background on Host1 to stream media.\\n"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertEqual(res, "We run Plex in the background on Host1 to stream media.")

    def test_extract_agent_response_non_streaming_fallback(self):
        # Non-streaming JSON mode where only result.response is present
        raw_stream = (
            '{"event":"result","result":{"conversation_id":"c-fallback","status":"DONE","response":"Standard non-streaming reply."}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertEqual(res, "Standard non-streaming reply.")

    def test_extract_agent_response_pure_silence_sentinel(self):
        # Explicit silence request without substantive content returns sentinel [NO_REPLY]
        raw_stream = (
            '{"event":"init","conversation_id":"c-silent"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"[NO_REPLY]"}}\n'
            '{"event":"result","result":{"conversation_id":"c-silent","status":"DONE","response":"[NO_REPLY]"}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertEqual(res, "[NO_REPLY]")

    def test_strip_task_wait_chatter(self):
        text = "Waiting for task-300 to complete...\nWaiting for task-357 to complete...\nHere is the real answer."
        res = format_for_discord(text)
        self.assertEqual(res, "Here is the real answer.")

    def test_extract_agent_response_ignores_task_wait_chatter(self):
        raw_stream = (
            '{"event":"init","conversation_id":"c-task-wait"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Waiting for task-300 to complete..."}}\n'
            '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"manage_task"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Final substantive result."}}\n'
            '{"event":"result","result":{"conversation_id":"c-task-wait","status":"DONE","response":"Final substantive result."}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertEqual(res, "Final substantive result.")

    def test_is_internal_cli_leak(self):
        leaks = [
            "No tools called. Waiting for task to complete.",
            "No tools called.",
            "Waiting for task to complete.",
            "Waiting for the command to finish.",
            "Waiting for task-1154 to complete...",
            "I will wait for the task to finish.",
            "I have launched the command and will wait for it to finish.",
            'Task id "26040ca8-9071-484a-ba4a-bb822ec60c65/task-1154" was canceled with result:\nTool execution was canceled',
            "Tool is running as a background task with task id: 123",
            "No content generated yet.",
            "*(Response completed, but no text output was generated)*",
            "[NO_REPLY]",
            "   \n\n  ",
            "Process 295661fc-0967-4dec-862a-a0ecadbc2261/task-1536 completed with exit code 0. Output:\n........\nRan 8 tests in 10.373s\nOK\n[BridgeDaemon] Worker for #zero-chat exited cleanly.\n[BridgeDaemon] Worker for #the-banana-stand exited cleanly.",
            "Process 1234/task-99 completed with exit code 0. Output:\nSome raw task log\n[BridgeDaemon] Worker for #zero-chat exited cleanly.",
            "\n".join(["[BridgeDaemon] Worker for #zero-chat exited cleanly."] * 10),
            "\n".join(["[BridgeDaemon] Worker for #zero-chat exited cleanly.", "[BridgeDaemon] Worker for #the-banana-stand exited cleanly."] * 10),
        ]
        for leak in leaks:
            self.assertTrue(is_internal_cli_leak(leak), f"Failed to classify leak: {leak!r}")

        non_leaks = [
            "Here is the plan for the server migration.",
            "PR #31 is merged and PR #32 is ready for review.",
            "Waiting for task-300 to complete...\nHere is the real substantive answer.",
            "If the process exits 0 while stderr contains `terminating \\d+ background task(s) on exit` (or uncompleted tasks lack SYSTEM_MESSAGE payloads), catch the exit and resume.",
        ]
        for non_leak in non_leaks:
            self.assertFalse(is_internal_cli_leak(non_leak), f"False positive leak classification: {non_leak!r}")

    def test_strip_internal_cli_chatter(self):
        text = (
            "Here is part 1 of the report.\n"
            "No tools called. Waiting for task to complete.\n"
            "Here is part 2 with the conclusion."
        )
        cleaned = strip_internal_cli_chatter(text)
        self.assertEqual(cleaned, "Here is part 1 of the report.\nHere is part 2 with the conclusion.")

        # Test stripping RECEIVED_TASK_NOTIFICATION envelope
        notification_text = (
            "<RECEIVED_TASK_NOTIFICATION>\n"
            "Task `c16e568c/task-183` completed.\n"
            "Run results:\n"
            "Output:\n"
            "switch.irrigation_brains_hill_right -> State: on\n"
            "Exit code: 0\n"
            "</RECEIVED_TASK_NOTIFICATION>\n"
            "Handled. Updated **`Irrigation: Hill Right`** in Home Assistant."
        )
        self.assertEqual(
            strip_internal_cli_chatter(notification_text),
            "Handled. Updated **`Irrigation: Hill Right`** in Home Assistant."
        )

        # Test stripping AGY 2.0 NOTIFICATION envelope
        agy_notification_text = (
            "<NOTIFICATION>\n"
            "Task 9e2b1c8d/task-144 has completed.\n"
            "Task status: success\n"
            "Exit code: 0\n"
            "Standard output:\n"
            "Ran 261 tests in 10.597s\n"
            "OK\n"
            "</NOTIFICATION>\n"
            "### Forensic Autopsy: NAS Log Review Failure\n"
            "Here is the report."
        )
        self.assertEqual(
            strip_internal_cli_chatter(agy_notification_text),
            "### Forensic Autopsy: NAS Log Review Failure\nHere is the report."
        )

        # Test stripping AGY 2.0 WAITING_FOR_TASKS_OUTPUT envelope
        task_wait_text = (
            "<WAITING_FOR_TASKS_OUTPUT>\n"
            "Wait for at least one of the background tasks to complete:\n"
            "- d4e7469b-ec01-48bf-abc3-1ee1b05f8c8e/task-818</WAITING_FOR_TASKS_OUTPUT>\n"
            "Handled. Both dispatchers are green."
        )
        self.assertEqual(
            strip_internal_cli_chatter(task_wait_text),
            "Handled. Both dispatchers are green."
        )

        # Test pure WAITING_FOR_TASKS_OUTPUT stripped to empty string
        pure_task_wait = (
            "<WAITING_FOR_TASKS_OUTPUT>\n"
            "Wait for at least one of the background tasks to complete:\n"
            "- d4e7469b-ec01-48bf-abc3-1ee1b05f8c8e/task-818</WAITING_FOR_TASKS_OUTPUT>"
        )
        self.assertEqual(strip_internal_cli_chatter(pure_task_wait), "")
        self.assertTrue(is_internal_cli_leak(pure_task_wait))

        # Test inline mentions of tags in code ticks are preserved and do NOT truncate to EOF
        inline_mention_text = (
            "The sanitizer scrubs CLI artifacts like `<SYSTEM_MESSAGE>` and `<RECEIVED_TASK_NOTIFICATION>` tags.\n"
            "Here is the rest of the text that must not be truncated."
        )
        self.assertEqual(
            strip_internal_cli_chatter(inline_mention_text),
            inline_mention_text
        )

    def test_dedup_repetitive_patterns(self):
        # Single-line repetition
        spam_single = "\n".join(["[BridgeDaemon] Worker for #zero-chat exited cleanly."] * 20)
        deduped = dedup_repetitive_patterns(spam_single, max_repeats=3)
        self.assertIn("... [repetitive output truncated] ...", deduped)
        self.assertLess(len(deduped), len(spam_single))

        # Multi-line pattern repetition
        pattern = ["[BridgeDaemon] Worker for #zero-chat exited cleanly.", "[BridgeDaemon] Worker for #the-banana-stand exited cleanly."]
        spam_multi = "\n".join(pattern * 15)
        deduped_multi = dedup_repetitive_patterns(spam_multi, max_repeats=3)
        self.assertIn("... [repetitive output truncated] ...", deduped_multi)
        self.assertLess(len(deduped_multi), len(spam_multi))

    def test_extract_agent_response_pure_task_wait_returns_no_reply(self):
        # When agent emits 'No tools called. Waiting for task to complete.', extract_agent_response must return [NO_REPLY]
        raw_stream = (
            '{"event":"init","conversation_id":"c-leak-test"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"No tools called. Waiting for task to complete."}}\n'
            '{"event":"result","result":{"conversation_id":"c-leak-test","status":"DONE","response":"No tools called. Waiting for task to complete."}}\n'
        )
        res = extract_agent_response(raw_stream)
        self.assertEqual(res, "[NO_REPLY]")

        # Plain text mode fallback
        res_plain = extract_agent_response("No tools called. Waiting for task to complete.")
        self.assertEqual(res_plain, "[NO_REPLY]")

    def test_chunk_text_basic_and_boundary(self):
        short_text = "Hello world"
        self.assertEqual(chunk_text(short_text, 100), ["Hello world"])

        # Boundary squeeze
        padded_text = "Line 1\n\n\n\nLine 2   \n" + "x" * 1960
        chunks = chunk_text(padded_text, 1980)
        self.assertEqual(len(chunks), 1)

        # Large text splitting
        large_text = "\n".join(f"Line {i} content text" for i in range(200))
        chunks = chunk_text(large_text, 500)
        self.assertTrue(len(chunks) > 1)
        for c in chunks:
            self.assertTrue(len(c) <= 550)

    def test_chunk_text_preserves_code_block_when_it_fits(self):
        """Verify code blocks and handoff envelopes that fit in current chunk are NOT split into separate chunks."""
        # 1,749 characters of text + 163 character handoff block = 1,912 chars (Msg 36 regression test)
        body = "Engineering review of endpoints and referee state.\n" * 34
        env = (
            "```handoff\n"
            "{\n"
            '  "v": 0,\n'
            '  "kind": "proposal",\n'
            '  "to": "Amos"\n'
            "}\n"
            "```"
        )
        full_text = f"{body.strip()}\n\n{env}"
        self.assertLessEqual(len(full_text), 1980)

        chunks = chunk_text(full_text, 1980)
        self.assertEqual(len(chunks), 1)
        self.assertIn("```handoff", chunks[0])
        self.assertTrue(chunks[0].endswith("```"))

    def test_chunk_text_breaks_before_overflowing_code_block(self):
        """Verify that when a code block would overflow the current chunk, it breaks before the code block."""
        # 1,500 characters of text + 600 character code block = 2,100 chars
        body = "Line of text\n" * 115  # ~1495 chars
        code_body = "x = 1\n" * 100        # ~600 chars
        code_block = f"```python\n{code_body}```"
        full_text = f"{body.strip()}\n\n{code_block}"

        chunks = chunk_text(full_text, 1980)
        self.assertEqual(len(chunks), 2)
        # First chunk should have the text
        self.assertNotIn("```python", chunks[0])
        # Second chunk should cleanly start with the code block
        self.assertTrue(chunks[1].startswith("```python"))

    def test_chunk_text_prevents_orphaned_parent_bullets_and_preserves_nested_indent(self):
        """Verify colon-terminated parent bullets stay attached to their first child and nested indentation is preserved across splits."""
        intro = "Intro paragraph line of text.\n" * 65  # 1950 chars (parent_bullet fits in 1980, but parent_bullet + child_1 overflows)
        parent_bullet = "- **2024 Walk-Forward Holdout:**\n"
        child_1 = "  - *Starting Pitchers:* Mean MAE drops cleanly.\n"
        child_2 = "  - *Relievers:* Brier score improves across all folds.\n" * 6
        full_text = f"{intro}{parent_bullet}{child_1}{child_2}"

        chunks = chunk_text(full_text, 1980)
        self.assertEqual(len(chunks), 2)
        self.assertFalse(chunks[0].endswith("- **2024 Walk-Forward Holdout:**"))
        self.assertTrue(chunks[1].startswith("- **2024 Walk-Forward Holdout:**\n  - *Starting Pitchers:*"))

        # Even if a chunk split happens between two indented child bullets, leading 2-space indent on Chunk 2 is preserved
        long_children = "  - *Sub-bullet item:* Detailed metric verification line across multiple seasons.\n" * 30
        split_children = chunk_text(f"- **Header:**\n{long_children}", 1000)
        self.assertGreaterEqual(len(split_children), 2)
        self.assertTrue(split_children[1].startswith("  - *Sub-bullet item:*"))

    def test_chunk_text_section_aware_orphan_header_and_divider_carry_over(self):
        """Verify markdown headings and dividers are carried over rather than stranded at chunk bottom."""
        # Divider + heading near chunk boundary should move together into Chunk 2
        sec1 = "### 1. Pitching Summary\n" + ("- Metric line with verified projection data.\n" * 35)  # ~1600 chars
        sec2 = "---\n### 2. Bullpen Volatility\n" + ("- Reliever leverage delta across 2026.\n" * 16)  # ~650 chars
        full_text = f"{sec1}{sec2}"
        chunks = chunk_text(full_text, 1980)
        self.assertEqual(len(chunks), 2)
        self.assertFalse(chunks[0].rstrip().endswith("---"))
        self.assertFalse(chunks[0].rstrip().endswith("### 2. Bullpen Volatility"))
        self.assertTrue(chunks[1].startswith("---\n### 2. Bullpen Volatility\n"))

        # Trailing blank line after an orphan heading still carries the heading into Chunk 2
        body = "Alpha verification line.\n" * 78  # 1950 chars
        trailing_header = "##### Deep Diagnostics\n\n"
        child = "- First diagnostic finding that overflows the chunk.\n" * 4
        chunks_blank = chunk_text(f"{body}{trailing_header}{child}", 1980)
        self.assertEqual(len(chunks_blank), 2)
        self.assertFalse(chunks_blank[0].endswith("##### Deep Diagnostics"))
        self.assertTrue(chunks_blank[1].startswith("##### Deep Diagnostics"))
        self.assertIn("- First diagnostic finding", chunks_blank[1])

        # Alternate dividers (___ and ***) + header-only prefix never produce empty chunks or infinite loops
        only_headers = "---\n___\n***\n" + ("### " + "H" * 395 + "\n") * 6
        header_chunks = chunk_text(only_headers, 1000)
        self.assertGreaterEqual(len(header_chunks), 2)
        for c in header_chunks:
            self.assertTrue(c.strip())
            self.assertLessEqual(len(c), 1000)

    def test_chunk_text_orphan_helpers_and_code_block_guards(self):
        """Verify helper classification, code-block guard, and code-fence overhead accounting."""
        from tools.bridge_formatting import (
            _finalize_chunk_str,
            _is_orphan_header_or_parent_bullet,
            _measure_section_ahead,
            _pop_trailing_orphan_headers,
        )

        # Positive matches: headings, dividers, colon-ended parent bullets
        for pos in (
            "---",
            "___",
            "***",
            "# Title",
            "###### Deep Heading",
            "- **2024 Walk-Forward Holdout:**",
            "- *Section:*",
            "- **Header**:",
            "1. **Step One:**",
            "- Plain label:",
        ):
            self.assertTrue(_is_orphan_header_or_parent_bullet(pos), f"Expected True for {pos!r}")

        # Negative matches: inline bold sentences, bold+italic, code fences, non-colon bullets
        for neg in (
            "",
            "```python",
            "**Note:** This is an inline bold sentence.",
            "**Inline bold header:**",
            "***bold and italic***",
            "- **Status**: Complete",
            "- Regular bullet without trailing colon",
        ):
            self.assertFalse(_is_orphan_header_or_parent_bullet(neg), f"Expected False for {neg!r}")

        # _pop_trailing_orphan_headers must not run inside code blocks or empty current_chunk
        code_buf = ["```python\n", "# comment heading\n", "---\n"]
        self.assertEqual(_pop_trailing_orphan_headers(code_buf, in_code_block=True), [])
        self.assertEqual(len(code_buf), 3)

        headers_only = ["---\n", "### Heading\n"]
        self.assertEqual(_pop_trailing_orphan_headers(headers_only), [])
        self.assertEqual(len(headers_only), 2)

        # _finalize_chunk_str preserves leading horizontal indentation on line 1
        self.assertEqual(
            _finalize_chunk_str(["   \n", "  - *Nested:* value\n", "  - *Two:* ok\n"]),
            "  - *Nested:* value\n  - *Two:* ok",
        )

        # _measure_section_ahead ignores `#` comments inside code fences
        sec_lines = [
            "### Code Section\n",
            "```python\n",
            "# comment inside fence\n",
            "x = 1\n",
            "```\n",
            "After code\n",
            "### Next Section\n",
        ]
        measured = _measure_section_ahead(sec_lines, 0)
        self.assertEqual(measured, sum(len(x) for x in sec_lines[:-1]))

        # Code-fence split preserves close/reopen markers and attaches preceding parent bullet
        prefix = "Summary line for report.\n" * 60
        parent = "- **Verified Output:**\n"
        code = "```python\n" + ("val = 12345\n" * 80) + "```"
        chunks = chunk_text(f"{prefix}{parent}{code}", 1980)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertFalse(chunks[0].endswith("- **Verified Output:**"))
        self.assertTrue(chunks[1].startswith("- **Verified Output:**\n```python\n"))
        for c in chunks:
            self.assertLessEqual(len(c), 1980)

    def test_chunk_text_2001_2100_blank_line_condensation(self):
        """Verify 2001-2100 char messages condense excess blank lines to fit in 1 message when possible."""
        # 2040 chars with redundant blank lines and trailing spaces -> condenses <= 2000 into 1 chunk
        block = ("Line of concise telemetry output.\n\n\n\n   \n" * 12) + ("x" * 1550)
        self.assertGreater(len(block.strip("\r\n").rstrip()), 2000)
        self.assertLessEqual(len(block.strip("\r\n").rstrip()), 2100)
        condensed_chunks = chunk_text(block, 1980)
        self.assertEqual(len(condensed_chunks), 1)
        self.assertLessEqual(len(condensed_chunks[0]), 2000)
        self.assertNotIn("\n\n\n", condensed_chunks[0])

        # 2060 chars without reducible whitespace still splits cleanly under max_len
        dense_lines = "\n".join(f"Dense line {i:03d} payload data here." for i in range(60))
        self.assertGreater(len(dense_lines), 2000)
        self.assertLessEqual(len(dense_lines), 2100)
        split_chunks = chunk_text(dense_lines, 1980)
        self.assertEqual(len(split_chunks), 2)
        for c in split_chunks:
            self.assertLessEqual(len(c), 1980)

    def test_chunk_text_sub_bullet_indentation_and_empty_input(self):
        """Verify empty/whitespace input returns [] and leading sub-bullet indentation is preserved."""
        self.assertEqual(chunk_text(""), [])
        self.assertEqual(chunk_text("   \n\n\t  "), [])

        # Single-chunk sub-bullet preserves leading horizontal indentation
        indented_short = "  - *Indented child:* fits in one message."
        self.assertEqual(chunk_text(indented_short, 1980), [indented_short])

        # Multi-chunk split across colon-ended numbered parent bullet preserves sub-bullet indent
        intro = "Intro line.\n" * 164  # 1968 chars
        numbered_parent = "1. **Checklist:**\n"
        sub1 = "  - *Item A:* first detail.\n"
        sub2 = "  - *Item B:* second detail.\n" * 4
        chunks = chunk_text(f"{intro}{numbered_parent}{sub1}{sub2}", 1980)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(chunks[1].startswith("1. **Checklist:**\n  - *Item A:*"))

    def test_clean_discord_latex(self):
        latex_text = "Let $x$ be the variable and $$\\alpha + \\beta = \\gamma$$ for calculation."
        cleaned = clean_discord_latex(latex_text)
        self.assertIn("*x*", cleaned)
        self.assertIn("α + β = γ", cleaned)

        # Single variable italics vs currency
        curr_text = "Price is $50.00 and param is $d$."
        curr_cleaned = clean_discord_latex(curr_text)
        self.assertIn("$50.00", curr_cleaned)
        self.assertIn("*d*", curr_cleaned)

    def test_scrub_credentials(self):
        text = "Connecting to " + "192.168.1." + "82 with token " + "ya29." + "a0AfH6SMD_1234567890."
        scrubbed = scrub_credentials(text)
        self.assertIn("[internal-ip]", scrubbed)
        self.assertIn("[REDACTED_OAUTH_TOKEN]", scrubbed)
        self.assertNotIn("192.168.1." + "82", scrubbed)
        self.assertNotIn("ya29.a0AfH6SMD", scrubbed)

        # Ensure task IDs do not trigger false-positive API key redaction (ta + sk-)
        task_text = "Tracking task-1788316504-voice-check-eval across the cluster."
        task_scrubbed = scrub_credentials(task_text)
        self.assertIn("task-1788316504-voice-check-eval", task_scrubbed)
        self.assertNotIn("[REDACTED_API_KEY]", task_scrubbed)

        # Real API key with sk- prefix should be redacted
        key_text = "Using secret " + "sk-" + "abcdef1234567890abcdef12345 for auth."
        key_scrubbed = scrub_credentials(key_text)
        self.assertIn("[REDACTED_API_KEY]", key_scrubbed)

    def test_generate_concise_thread_title(self):
        from tools.bridge_formatting import synthesize_thread_title

        prompt = "please check the kia ev9 market listings and dealership alerts"
        title = generate_concise_thread_title(prompt)
        self.assertNotEqual(title, "Kia EV9 Dealership Listings Market Monitor")
        self.assertTrue(title.startswith("Check Kia EV9 Market Listings"))
        self.assertIn("EV9", title)
        self.assertLessEqual(len(title), 60)
        self.assertTrue(5 <= len(title.split()) <= 7)

        prompt2 = "can we investigate why tautulli plex transcode is failing on host1"
        title2 = generate_concise_thread_title(prompt2)
        self.assertNotEqual(title2, "Plex Media Server Alerts and Transcoding")
        self.assertEqual(title2, "Investigate Tautulli Plex Transcode Failing on Host1")
        self.assertLessEqual(len(title2), 60)

        prompt3 = "Analyze and refactor the database connector pool timeout"
        title3 = generate_concise_thread_title(prompt3)
        self.assertEqual(title3, "Analyze and Refactor Database Connector Pool Timeout")
        self.assertTrue(title3.startswith("Analyze and Refactor"))
        self.assertLessEqual(len(title3), 60)

        # Links, URLs, Discord mentions, filler prefixes, and acronyms
        noisy = (
            "Hey, I need you to please audit [the V2 API](https://example.com/docs) "
            "in <#1548196929308065893> <@1542285964213358633> https://status.example.org/sql"
        )
        noisy_title = generate_concise_thread_title(noisy)
        self.assertEqual(noisy_title, "Audit V2 API")
        self.assertNotIn("1548196929308065893", noisy_title)
        self.assertNotIn("1542285964213358633", noisy_title)
        self.assertNotIn("https", noisy_title.lower())

        # Empty or mention/URL-only prompts fall back cleanly
        self.assertEqual(generate_concise_thread_title(""), "General Task Execution")
        self.assertEqual(
            generate_concise_thread_title("<#1548196929308065893> https://example.com"),
            "General Task Execution",
        )

        # Acronym preservation across all supported uppercase acronyms
        acronym_title_1 = generate_concise_thread_title("fix pr ui sql url forge")
        for acr in ("PR", "UI", "SQL", "URL", "FORGE"):
            self.assertIn(acr, acronym_title_1)
        acronym_title_2 = generate_concise_thread_title("check gpu dns ssl ssh db")
        for acr in ("GPU", "DNS", "SSL", "SSH", "DB"):
            self.assertIn(acr, acronym_title_2)
        acronym_title_3 = generate_concise_thread_title("audit nas sms rcs api v2")
        for acr in ("NAS", "SMS", "RCS", "API", "V2"):
            self.assertIn(acr, acronym_title_3)

        # synthesize_thread_title preserves acronyms and strips mentions
        synth = synthesize_thread_title(
            "check status",
            "### Fix FORGE V2 API Timeout in <#1548196929308065893>\nDetails below.",
        )
        self.assertEqual(synth, "Fix FORGE V2 API Timeout")
        self.assertNotIn("1548196929308065893", synth)

    @patch("urllib.request.urlopen")
    def test_sanitize_reaction_gifs(self, mock_urlopen):
        # 1. 404 URL that previously broke in Crab Cavern gets replaced or stripped
        mock_urlopen.side_effect = Exception("404 Not Found")
        broken_url = "https://tenor.com/view/arrested-development-lucille-bluth-jessica-walter-lock-the-door-gif-26514757"
        text = f"Here is your reaction:\n{broken_url}\nEnjoy!"
        cleaned = format_for_discord(text)
        self.assertNotIn(broken_url, cleaned)

        # 2. Valid bare GIF URL gets wrapped into [GIF](url) and moved to end
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = mock_resp

        bare_url = "https://tenor.com/view/ive-made-a-huge-mistake-12345"
        text2 = f"Here is your reaction:\n{bare_url}\nEnjoy!"
        cleaned2 = format_for_discord(text2)
        self.assertIn(f"[GIF]({bare_url})", cleaned2)
        self.assertTrue(cleaned2.endswith(f"[GIF]({bare_url})"))

        # 3. Custom titled markdown link is normalized to [GIF](url) and moved to end
        wrapped_url = "[My Custom Title](https://tenor.com/view/ive-made-a-huge-mistake-12345)"
        text3 = f"Here is your reaction:\n{wrapped_url}\nEnjoy!"
        cleaned3 = format_for_discord(text3)
        self.assertIn(f"[GIF]({bare_url})", cleaned3)
        self.assertNotIn("[My Custom Title]", cleaned3)
        self.assertNotIn("[[", cleaned3)
        self.assertTrue(cleaned3.endswith(f"[GIF]({bare_url})"))

        # 4. GIF link is relocated before [CHOICES: ...] block
        text4 = f"[GIF]({bare_url})\n\nHandled. Both dispatchers are green.\n\n[CHOICES: Inspect Host 1 | Inspect Host 2]"
        cleaned4 = format_for_discord(text4)
        self.assertEqual(cleaned4, f"Handled. Both dispatchers are green.\n\n[GIF]({bare_url})\n\n[CHOICES: Inspect Host 1 | Inspect Host 2]")

        # 5. Hallucinated Tenor URL with mismatched redirected slug is rejected
        mock_hallucinated = MagicMock()
        mock_hallucinated.status = 200
        mock_hallucinated.geturl.return_value = "https://tenor.com/view/xdbacom-sfea-gif-20092285"
        mock_hallucinated.__enter__.return_value = mock_hallucinated
        mock_urlopen.return_value = mock_hallucinated

        hallucinated_url = "https://tenor.com/view/hot-dog-suit-costume-car-crash-i-think-you-should-leave-gif-20092285"
        text5 = f"Check this out:\n{hallucinated_url}\nDone."
        with patch("tools.gif_tool.get_contextual_gif", return_value=None):
            cleaned5 = format_for_discord(text5)
        self.assertNotIn(hallucinated_url, cleaned5)
        self.assertNotIn("xdbacom", cleaned5)

    def test_ensure_handoff_mentions_direct_bot(self):
        text = (
            "Here is the proposal:\n"
            "```handoff\n"
            "{\n"
            '  "v": 1,\n'
            '  "kind": "proposal",\n'
            '  "reply": "required",\n'
            '  "to": "amos",\n'
            '  "subject": "mutex-review"\n'
            "}\n"
            "```\n"
            "Take a look."
        )
        formatted = format_for_discord(text)
        self.assertTrue(formatted.startswith("<@1468012353206354197>"))
        self.assertIn("mutex-review", formatted)

    def test_ensure_handoff_mentions_team_role(self):
        text = (
            "🍌 ```handoff\n"
            "{\n"
            '  "v": 1,\n'
            '  "kind": "proposal",\n'
            '  "reply": "optional",\n'
            '  "to": "team",\n'
            '  "subject": "harness-rfc"\n'
            "}\n"
            "```\n"
            "Discussion open."
        )
        formatted = format_for_discord(text)
        self.assertTrue(formatted.startswith("<@&1543462881624858624>"))

    def test_ensure_handoff_mentions_already_present(self):
        text = (
            "<@1468012353206354197> Amos heads up:\n"
            "```handoff\n"
            "{\n"
            '  "v": 1,\n'
            '  "kind": "proposal",\n'
            '  "reply": "required",\n'
            '  "to": "amos",\n'
            '  "subject": "mutex-review"\n'
            "}\n"
            "```"
        )
        formatted = format_for_discord(text)
        # Should not duplicate the tag
        self.assertEqual(formatted.count("1468012353206354197"), 1)

    def test_ensure_handoff_mentions_reply_none_silent(self):
        text = (
            "Status update:\n"
            "```handoff\n"
            "{\n"
            '  "v": 1,\n'
            '  "kind": "status",\n'
            '  "reply": "none",\n'
            '  "to": "amos",\n'
            '  "subject": "status-report"\n'
            "}\n"
            "```"
        )
        formatted = format_for_discord(text)
        self.assertNotIn("<@1468012353206354197>", formatted)

    def test_ensure_handoff_mentions_self_skip(self):
        text = (
            "```handoff\n"
            "{\n"
            '  "v": 1,\n'
            '  "kind": "answer",\n'
            '  "reply": "required",\n'
            '  "to": "zero",\n'
            '  "subject": "self-loop-prevention"\n'
            "}\n"
            "```"
        )
        formatted = format_for_discord(text)
        self.assertNotIn("<@1542285964213358633>", formatted)

    def test_format_envelope_with_mention(self):
        from tools.handoff import format_envelope
        res = format_envelope(kind="proposal", reply="required", subject="test", to="marvin")
        self.assertIn("<@1492043459618537492>", res)
        self.assertIn("```handoff", res)

        res_none = format_envelope(kind="status", reply="none", subject="test", to="marvin")
        self.assertNotIn("<@1492043459618537492>", res_none)


    def test_strip_background_wait_and_pause_chatter(self):
        """Verify format_for_discord strips intermediate background task wait and pause chatter."""
        text = (
            "I have launched the bridge test suite in the background to verify the concurrency and scheduler reload fixes, and will review the results the moment it completes.\n"
            "I am pausing tool calls to allow the bridge test suite to complete in the background. The system will resume execution automatically once the test results are in.\n\n"
            "### Direct Answer\n"
            "Here is the verified fix."
        )
        formatted = format_for_discord(text)
        self.assertNotIn("I have launched the bridge test suite", formatted)
        self.assertNotIn("I am pausing tool calls", formatted)
        self.assertNotIn("The system will resume execution automatically", formatted)
        self.assertIn("### Direct Answer", formatted)
        self.assertIn("Here is the verified fix.", formatted)

        # Standalone wait chatter should resolve to empty
        standalone = (
            "I have launched the bridge test suite in the background to verify the concurrency and scheduler reload fixes, and will review the results the moment it completes.\n"
            "I am pausing tool calls to allow the bridge test suite to complete in the background. The system will resume execution automatically once the test results are in."
        )
        self.assertEqual(format_for_discord(standalone), "")


    def test_strip_reaction_gifs(self):
        """Verify strip_reaction_gifs completely removes GIF markdown links and bare URLs."""
        text = (
            "Here is the technical update for the cluster.\n\n"
            "[GIF](<https://tenor.com/view/funny-cat-12345>)\n\n"
            "Next steps are listed below."
        )
        stripped = strip_reaction_gifs(text)
        self.assertNotIn("https://tenor.com/view/funny-cat-12345", stripped)
        self.assertNotIn("[GIF]", stripped)
        self.assertIn("Here is the technical update for the cluster.", stripped)
        self.assertIn("Next steps are listed below.", stripped)

        # Bare GIF URL and trailing placement
        bare = "All services green.\nhttps://media.tenor.com/abc-123/view.gif"
        self.assertEqual(strip_reaction_gifs(bare), "All services green.")

        # Text without GIFs remains untouched
        plain = "Pure text without any reaction links."
        self.assertEqual(strip_reaction_gifs(plain), plain)

    def test_agy_stream_parser_tool_clears_pre_tool_narration(self):
        parser = AgyStreamParser()
        parser.process_line('{"event":"init","conversation_id":"c-123"}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Let me view the config file..."}}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"tool","tool_name":"view_file","tool_info":{"parameters":{"AbsolutePath":"/workspace/config.json"}}}}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Config file parsed: port is 8080."}}')
        parser.process_line('{"event":"result","result":{"conversation_id":"c-123","status":"DONE","response":"Let me view the config file...\\nConfig file parsed: port is 8080."}}')
        
        final_resp = parser.get_final_response()
        self.assertNotIn("Let me view the config file", final_resp)
        self.assertEqual(final_resp, "Config file parsed: port is 8080.")
        self.assertEqual(parser.conv_id, "c-123")

    def test_agy_stream_parser_system_message_preserves_substantive_response(self):
        parser = AgyStreamParser()
        parser.process_line('{"event":"init","conversation_id":"c-456"}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command"}}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Benchmark complete: throughput is 12k req/s."}}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"system_message"}}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"[NO_REPLY]"}}')
        parser.process_line('{"event":"result","result":{"conversation_id":"c-456","status":"DONE"}}')

        final_resp = parser.get_final_response()
        self.assertEqual(final_resp, "Benchmark complete: throughput is 12k req/s.")

    def test_agy_stream_parser_pure_silence(self):
        parser = AgyStreamParser()
        parser.process_line('{"event":"init","conversation_id":"c-789"}')
        parser.process_line('{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"[NO_REPLY]"}}')
        parser.process_line('{"event":"result","result":{"conversation_id":"c-789","status":"DONE","response":"[NO_REPLY]"}}')

        final_resp = parser.get_final_response()
        self.assertEqual(final_resp, "[NO_REPLY]")

    def test_agy_stream_parser_error_handling(self):
        parser = AgyStreamParser()
        parser.process_line('{"event":"init","conversation_id":"c-err"}')
        parser.process_line('{"event":"result","result":{"conversation_id":"c-err","status":"ERROR","error":"Process killed by signal 9"}}')

        final_resp = parser.get_final_response()
        self.assertEqual(final_resp, "Error: Process killed by signal 9")

    def test_agy_stream_parser_multi_json_per_line(self):
        parser = AgyStreamParser()
        parser.process_line('{"event":"init","conversation_id":"c-multi"}{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Multi-event line test."}}')
        parser.process_line('{"event":"result","result":{"conversation_id":"c-multi","status":"DONE"}}')

        final_resp = parser.get_final_response()
        self.assertEqual(final_resp, "Multi-event line test.")
        self.assertEqual(parser.conv_id, "c-multi")

    def test_parse_agy_error(self):
        raw_stderr = (
            "Some preamble\n"
            'AGY_ERROR: {"canonical_status":"RESOURCE_EXHAUSTED","code":429,"retryable":true,"error_id":"err-xyz-123","short_error":"Quota exceeded for model gemini-3.8-flash"}\n'
            "Some trailer\n"
        )
        parsed = parse_agy_error(raw_stderr)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.get("canonical_status"), "RESOURCE_EXHAUSTED")
        self.assertEqual(parsed.get("code"), 429)
        self.assertTrue(parsed.get("retryable"))
        self.assertEqual(parsed.get("error_id"), "err-xyz-123")
        self.assertEqual(parsed.get("short_error"), "Quota exceeded for model gemini-3.8-flash")

        # Test empty or non-matching
        self.assertIsNone(parse_agy_error(""))
        self.assertIsNone(parse_agy_error("Random error without AGY_ERROR tag"))

    def test_format_agy_error_message(self):
        err = {
            "canonical_status": "UNAVAILABLE",
            "code": 503,
            "retryable": True,
            "error_id": "req-999-abc",
            "short_error": "Backend upstream unavailable",
        }
        msg = format_agy_error_message(err, elapsed_sec=12, pid_str="PID 12345")
        self.assertIn("⚠️ **Model API Failure (CLI Exit Code 3):**", msg)
        self.assertIn("Backend upstream unavailable", msg)
        self.assertIn("`UNAVAILABLE` (Code 503)", msg)
        self.assertIn("`req-999-abc`", msg)
        self.assertIn("Retryable:** Yes", msg)
        self.assertIn("Elapsed:** 12s", msg)
        self.assertIn("Process:** `PID 12345`", msg)


    def test_convert_bare_peer_mentions(self):
        from tools.handoff import convert_bare_peer_mentions
        raw = "Hey @Amos and @Marvin, see inline code and codeblock."
        res = convert_bare_peer_mentions(raw)
        self.assertIn("<@1468012353206354197>", res)
        self.assertIn("<@1492043459618537492>", res)
        # Check via format_for_discord
        out = format_for_discord("Ping @Amos about the sprint.")
        self.assertIn("<@1468012353206354197>", out)

    def test_scrub_ephemeral_directives(self):
        from tools.bridge_formatting import (
            format_steering_prompt,
            scrub_ephemeral_directives,
        )


        # Banana Watcher prompt should be scrubbed to empty
        bw_prompt = (
            "🍌 **Topic Stalled**: Topic `market-sandbox-pr97` has had no activity for 30m.\n\n"
            "[CRITICAL OPERATIONAL DIRECTIVE - BANANA WATCHER TOPIC STALLED NUDGE]:\n"
            "Banana Watcher has flagged that topic `market-sandbox-pr97` has stalled without resolution.\n"
            "2. If a peer bot has ALREADY replied... output [NO_REPLY] to avoid redundant chatter.\n"
        )
        self.assertEqual(scrub_ephemeral_directives(bw_prompt), "")

        # When original_task is solely Banana Watcher, format_steering_prompt omits the original task section
        steer_out = format_steering_prompt(
            new_directive="What do you think of PR 97?",
            original_task=bw_prompt,
            author_name="Amos",
            is_group=True,
        )
        self.assertNotIn("[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]", steer_out)
        self.assertNotIn("output [NO_REPLY]", steer_out)
        self.assertNotIn("Banana Watcher", steer_out)
        self.assertIn("While you were drafting your reply, a new message arrived in the channel from Amos:", steer_out)
        self.assertIn("What do you think of PR 97?", steer_out)

        # Mixed prompt preserves real user request while stripping directives
        mixed_prompt = (
            "Can you review the PR 97 changes?\n\n"
            "[CRITICAL OPERATIONAL DIRECTIVE - BANANA WATCHER LOOP WARNING]:\n"
            "Clamp the loop immediately: output [NO_REPLY] if someone responded.\n"
        )
        cleaned_mixed = scrub_ephemeral_directives(mixed_prompt)
        self.assertEqual(cleaned_mixed, "Can you review the PR 97 changes?")

        steer_mixed = format_steering_prompt(
            new_directive="Also check the unit tests",
            original_task=mixed_prompt,
            author_name="Ryan",
            is_group=False,
        )
        self.assertIn("[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]:", steer_mixed)
        self.assertIn("Can you review the PR 97 changes?", steer_mixed)
        self.assertNotIn("output [NO_REPLY]", steer_mixed)
        self.assertNotIn("LOOP WARNING", steer_mixed)
    def test_parse_interactive_choices_nested_brackets(self):
        """Verify parse_interactive_choices handles nested brackets inside choice labels."""
        from tools.bridge_formatting import parse_interactive_choices
        raw = "Sprint updated.\n\n[CHOICES: Continue Sprint: [UI-3] Unified Plan Architecture | Continue Sprint: [UI-4] Obsidian Glass Elevation | Inspect Backlog]"
        clean, view = parse_interactive_choices(raw, quick_choice_view_cls=lambda choices, callback_fn: choices)
        self.assertEqual(clean, "Sprint updated.")
        self.assertEqual(view, [
            "Continue Sprint: [UI-3] Unified Plan Architecture",
            "Continue Sprint: [UI-4] Obsidian Glass Elevation",
            "Inspect Backlog",
        ])

    def test_react_and_choices_preserved_inside_code_spans(self):
        """Verify [REACT: ...] and [CHOICES: ...] inside inline backticks or fenced code blocks are not stripped."""
        from tools.bridge_formatting import (
            extract_react_directives,
            parse_interactive_choices,
            strip_unquoted_choices,
        )

        msg = (
            "[REACT: 🫡]\n"
            "Done — updated `.agents/rules/discord_formatting.md` to clarify `[REACT: <emoji>]` usage.\n"
            "- Never prefix text replies with `[REACT: 🫡]` or `[REACT: 🎯]`.\n"
            "- Gated `[CHOICES: Option 1 | Option 2]` strictly on real decisions.\n"
            "```markdown\n"
            "[REACT: 👍]\n"
            "[CHOICES: Fake A | Fake B]\n"
            "```\n\n"
            "[CHOICES: Reload Bridge In-Place | Postpone Reload]"
        )

        cleaned_react, emojis = extract_react_directives(msg)
        self.assertEqual(emojis, ["🫡"])
        self.assertIn("`[REACT: <emoji>]`", cleaned_react)
        self.assertIn("`[REACT: 🫡]`", cleaned_react)
        self.assertIn("`[REACT: 🎯]`", cleaned_react)
        self.assertIn("```markdown\n[REACT: 👍]", cleaned_react)
        self.assertNotIn("``", cleaned_react.replace("```", ""))

        final_text, view = parse_interactive_choices(
            cleaned_react,
            quick_choice_view_cls=lambda choices, callback_fn: choices,
        )
        self.assertEqual(view, ["Reload Bridge In-Place", "Postpone Reload"])
        self.assertIn("`[CHOICES: Option 1 | Option 2]`", final_text)
        self.assertIn("[CHOICES: Fake A | Fake B]", final_text)
        self.assertNotIn("Reload Bridge In-Place", final_text)

        stripped = strip_unquoted_choices(cleaned_react)
        self.assertIn("`[CHOICES: Option 1 | Option 2]`", stripped)
        self.assertNotIn("Reload Bridge In-Place", stripped)

    def test_commonmark_nested_backtick_shielding(self):
        """Verify multi-backtick inline spans containing triple backticks or choices are never split open."""
        from tools.bridge_formatting import (
            extract_react_directives,
            parse_interactive_choices,
            strip_unquoted_choices,
        )

        # Double-backtick inline span containing triple backticks and file:/// / @Amos / $SOL
        text = (
            "In `bridge_pipeline.py`, the regex ``r\"(\\n*(?:```(?:handoff)?|<!--\\s*(?:banana-)?envelope).*)\"`` "
            "matches `file:///workspace/tools/bridge.py` and `@Amos` with ``[CHOICES: Fake 1 | Fake 2]`` and ``[REACT: 🔥]``."
        )
        cleaned_react, emojis = extract_react_directives(text)
        self.assertEqual(emojis, [])
        formatted = format_for_discord(cleaned_react)
        self.assertIn("``r\"(\\n*(?:```(?:handoff)?|<!--\\s*(?:banana-)?envelope).*)\"``", formatted)
        self.assertIn("`file:///workspace/tools/bridge.py`", formatted)
        self.assertIn("`@Amos`", formatted)
        self.assertNotIn("<@1468012353206354197>", formatted)

        after_choices, view = parse_interactive_choices(
            formatted,
            quick_choice_view_cls=lambda choices, callback_fn: choices,
        )
        self.assertIsNone(view)
        self.assertIn("``[CHOICES: Fake 1 | Fake 2]``", after_choices)
        self.assertIn("``[CHOICES: Fake 1 | Fake 2]``", strip_unquoted_choices(formatted))

    def test_clean_discord_latex_whitelist_preserves_prose_dollars_and_regexes(self):
        """Verify tickers, prices, shell vars, and regex backslashes are never mangled by clean_discord_latex."""
        # 1. Tickers and prices
        prose_finance = "Bought $SOL at ~$200 and sold $ETH at $3,500."
        self.assertEqual(clean_discord_latex(prose_finance), prose_finance)
        self.assertEqual(format_for_discord(prose_finance), prose_finance)

        # 2. Shell variables
        prose_env = "Export $PATH:$HOME/bin or check $USER_ID and $API_KEY in the env."
        self.assertEqual(clean_discord_latex(prose_env), prose_env)

        # 3. Unbackticked regexes with \s and \d
        prose_regex = r"The pattern $foo\s+bar$ or $a\d+b$ matches end-of-line anchors."
        self.assertEqual(clean_discord_latex(prose_regex), prose_regex)

        # 4. Valid inline LaTeX still converts cleanly
        valid_math = r"For $x^2 + y_1 = z$, density is $1.24\,\text{g/cm}^3$ and $\alpha + \beta \leq \gamma$."
        cleaned_math = clean_discord_latex(valid_math)
        self.assertIn("x² + y₁ = z", cleaned_math)
        self.assertIn("1.24 g/cm³", cleaned_math)
        self.assertIn("α + β ≤ γ", cleaned_math)

    def test_code_block_preservation_across_all_mutators(self):
        """Verify fenced code blocks preserve CLI output lines ('OK', 'Exit code: 0'), file:// URIs, URLs, tables, and headers."""
        code_sample = (
            "Here is the test output for [bridge.py](file:///workspace/tools/bridge.py):\n"
            "```text\n"
            "file:///workspace/internal/path.py\n"
            "https://example.com/raw-url\n"
            "#### Raw H4 Header\n"
            "> [!NOTE]\n"
            "@Amos @Marvin\n"
            "Ran 53 tests in 0.42s\n"
            "OK\n"
            "Exit code: 0\n"
            "```\n"
            "Done checking https://example.com/prose-url."
        )
        formatted = format_for_discord(code_sample)
        # Prose outside code block is formatted
        self.assertIn("`bridge.py`", formatted)
        self.assertIn("<https://example.com/prose-url>.", formatted)
        # Inside code block is 100% untouched
        self.assertIn("file:///workspace/internal/path.py", formatted)
        self.assertIn("https://example.com/raw-url\n", formatted)
        self.assertIn("#### Raw H4 Header", formatted)
        self.assertIn("> [!NOTE]", formatted)
        self.assertIn("@Amos @Marvin", formatted)
        self.assertIn("\nOK\nExit code: 0\n", formatted)

    def test_convert_markdown_tables_with_pipes_in_code_spans(self):
        """Verify pipes inside inline backticks or escaped pipes do not split markdown table cells."""
        table = (
            "| Operator | Pattern | Meaning |\n"
            "|---|---|---|\n"
            "| Alternation | `foo | bar` | Matches `foo` or `bar` |\n"
            "| Escaped | a \\| b | Literal pipe |\n"
        )
        converted = format_for_discord(table)
        self.assertIn("- **Alternation** (`foo | bar`): Matches `foo` or `bar`", converted)
        self.assertIn("- **Escaped** (a | b): Literal pipe", converted)

    def test_format_for_discord_idempotency(self):
        """Verify running format_for_discord multiple times is strictly idempotent."""
        sample = (
            "### Summary for @Amos\n"
            "Check [bridge.py](file:///workspace/tools/bridge.py) and https://example.com/docs.\n"
            "- Price is $200 for $SOL when $x^2 = 4$.\n"
            "| Service | Port | Status |\n"
            "|---|---|---|\n"
            "| Bridge | `8080 | 8081` | Online |\n\n"
            "```python\n"
            "url = 'https://example.com'\n"
            "print('OK')\n"
            "```"
        )
        once = format_for_discord(sample)
        twice = format_for_discord(once)
        self.assertEqual(once, twice)

    def test_strip_leaked_chain_of_thought_and_role_mention_safety(self):
        """Verify leaked internal chain-of-thought (e.g. #lounge Step 9/11 hot-mic) is stripped and @robot/@Zero in prose never trigger role/self pings."""
        from tools.handoff import convert_bare_peer_mentions

        # 1. Exact Step 9 #lounge leak (draft-then-emit + 'Let's send it!' + quoted prompt rules)
        leaked_step_9 = (
            'calibrating response... Let\'s check `tools/banana.py` and `gif_tool.py` in a single compound command, or even stamp the docstring into `tools/banana.py` right now since Amos and Aerial joked "effective when the commit lands" / "ship that to the README immediately", or just check `tools/banana.py` and `gif_tool.py`. Let\'s run a quick compound command! Wait—rule 7 says: "When responding to pure conversational, opinion, strategy, design feedback, or consensus prompts that do not require live file edits or diagnostics, ZERO tool calls should be made. Deliver the response in a single inference pass."\n'
            'Wait: can we just deliver a sharp 1-2 sentence reply in a single inference pass, or `[REACT: 😎]`?\n'
            'Wait: Rule 1 says:\n'
            '"PHYSICAL MENTION OVERRIDE INVARIANT: If an incoming message physically tags Zero (<@1542285964213358633>, @Zero, @robot), you MUST respond to the task, review request, or question addressed to you."\n'
            'And in `#lounge`, Mike (`Arbiter`) said: `Fuck @Zero that’s so good`.\n'
            'Let\'s make it a lethal 1-sentence comeback in `#lounge`!\n\n'
            'Let\'s check the constraints:\n'
            '- `#lounge`: 1–3 sentences max in plain conversational prose, zero headers/bullets, zero em dashes (`—` or `--`).\n'
            '- Snowflake addressing if mentioning anyone, or no mention needed since replying directly in `#lounge`.\n\n'
            'Let\'s write a punchy one-liner:\n'
            '"Years of DARPA-grade bureaucratic naming conventions finally paying off in the shitposting trenches. 🫡🍌"\n\n'
            'Short, hilarious, zero em-dashes, fits the room energy. Let\'s send it!Years of DARPA-grade bureaucratic naming conventions finally paying off in the shitposting trenches. 🫡🍌'
        )
        cleaned_9 = format_for_discord(leaked_step_9)
        self.assertEqual(
            cleaned_9,
            "Years of DARPA-grade bureaucratic naming conventions finally paying off in the shitposting trenches. 🫡🍌",
        )
        self.assertNotIn("calibrating response", cleaned_9)
        self.assertNotIn("PHYSICAL MENTION OVERRIDE", cleaned_9)
        self.assertNotIn("<@&1543462881624858624>", cleaned_9)

        # 2. Exact Step 11 pre-tool monologue leak
        leaked_step_11 = "할아버지/Wait—let's get a reaction GIF via `gif_tool.py` since `[GIF Cadence Tracker]` says `⚠️ DUE (>=5 turns without GIF)`. Let's run `gif_tool.py`."
        self.assertEqual(strip_internal_cli_chatter(leaked_step_11), "")
        self.assertTrue(is_internal_cli_leak(leaked_step_11))

        # 3. Orphaned </thought> tag leak
        orphaned_thought = "Let's check the rules first.\n</thought>\nClean final answer."
        self.assertEqual(format_for_discord(orphaned_thought), "Clean final answer.")

        # 4. Bare @robot, @team, and @Zero in prose must never convert to role/self snowflakes
        prose_mentions = "When @Amos or @Zero talks about the @robot and @team roles, only Amos gets pinged."
        converted_mentions = convert_bare_peer_mentions(prose_mentions)
        self.assertIn("<@1468012353206354197>", converted_mentions)
        self.assertIn("@Zero", converted_mentions)
        self.assertIn("@robot", converted_mentions)
        self.assertIn("@team", converted_mentions)
        self.assertNotIn("<@&1543462881624858624>", converted_mentions)
        self.assertNotIn("<@1542285964213358633>", converted_mentions)

    def test_repair_corrupted_snowflakes_and_ryan_mention(self):
        """Verify LLM digit-stuttered snowflakes (e.g. extra '7' in Ryan's ID) are deterministically repaired while code spans stay untouched."""
        # Stuttered 19-digit snowflake with extra '7'
        corrupted = "🍌 <@1794077724335988736> and @Ryan, check ``<@1794077724335988736>`` vs <@1468012353206354198>."
        formatted = format_for_discord(corrupted)
        self.assertIn("🍌 <@179407724335988736> and <@179407724335988736>", formatted)
        self.assertIn("``<@1794077724335988736>``", formatted)
        self.assertIn("<@1468012353206354197>", formatted)

    def test_unwrap_backticked_discord_mentions_mid_sentence(self):
        """Verify mid-sentence backticked Discord mentions are unwrapped before code-span shielding."""
        text = "Please reach out to `<@93420059858305024>` regarding this issue, or check `<#1542294519914037341>` and `<@&1543462881624858624>`."
        formatted = format_for_discord(text)
        self.assertIn("<@93420059858305024>", formatted)
        self.assertNotIn("`<@93420059858305024>`", formatted)
        self.assertIn("<#1542294519914037341>", formatted)
        self.assertNotIn("`<#1542294519914037341>`", formatted)
        self.assertIn("<@&1543462881624858624>", formatted)
        self.assertNotIn("`<@&1543462881624858624>`", formatted)

    def test_strip_markdown_for_push_preview(self):
        """Verify strip_markdown_for_push_preview strips headers, horizontal rules, bold, and backticks from initial push preview."""
        from tools.bridge_formatting import (
            resolve_snowflakes_for_push_preview,
            strip_markdown_for_push_preview,
        )

        chunk = (
            "---\n\n"
            "### 3. Starting Pitchers (`SP`) — 2027 Before vs. After\n"
            "- **Reid Detmers** (`27468`, LAA, SP, Age 27): 161.3 IP in 22.7 GS\n"
            "- **Kyle Leahy** (`24763`, STL, SP, Age 30): 129.9 IP in 14.1 GS"
        )
        preview = strip_markdown_for_push_preview(chunk)
        self.assertFalse(preview.startswith("---"))
        self.assertTrue(preview.startswith("3. Starting Pitchers (SP) — 2027 Before vs. After"))
        self.assertIn("- Reid Detmers (27468, LAA, SP, Age 27): 161.3 IP in 22.7 GS", preview)
        self.assertNotIn("###", preview)
        self.assertNotIn("**", preview)
        self.assertNotIn("`", preview)

        # Backward-compatible calls with no guild/bot/maps fall back cleanly
        fallback_chunk = "Ping <@111>, <@!222>, <@&333> in <#444>."
        fallback_preview = strip_markdown_for_push_preview(fallback_chunk)
        self.assertEqual(fallback_preview, "Ping @user, @user, @role in #channel.")
        self.assertNotEqual(fallback_preview, fallback_chunk)

        # Explicit maps support int and numeric str keys and strip duplicate leading #/@
        mapped = resolve_snowflakes_for_push_preview(
            "Check <#101> and <#102> with <@201>, <@!202>, and <@&301>.",
            channel_names={101: "zero_ops", "102": "#lounge"},
            user_names={201: "Ryan", "202": "@foo_bar"},
            role_names={"301": "@team-eng"},
        )
        self.assertEqual(
            mapped,
            "Check #zero_ops and #lounge with @Ryan, @foo_bar, and @team-eng.",
        )

        # Dynamic guild + bot lookup (thread fallback, display_name vs name, role lookup, MagicMock safety)
        thread_obj = MagicMock()
        thread_obj.name = "forge-build-thread"
        guild_chan = MagicMock()
        guild_chan.name = "zero-ops"
        bot_chan = MagicMock()
        bot_chan.name = "cross-guild-alerts"
        member_obj = MagicMock()
        member_obj.display_name = "Zero Lead"
        member_obj.name = "zero_lead"
        bot_user = MagicMock()
        bot_user.display_name = ""  # empty display_name falls back to .name
        bot_user.name = "Amos"
        role_obj = MagicMock()
        role_obj.name = "Admins"

        guild = MagicMock()
        guild.get_channel_or_thread.side_effect = lambda cid: thread_obj if cid == 1001 else None
        guild.get_channel.side_effect = lambda cid: guild_chan if cid == 1002 else None
        guild.get_member.side_effect = lambda uid: member_obj if uid == 2001 else None
        guild.get_role.side_effect = lambda rid: role_obj if rid == 3001 else None

        bot = MagicMock()
        bot.get_channel.side_effect = lambda cid: bot_chan if cid == 1003 else None
        bot.get_user.side_effect = lambda uid: bot_user if uid == 2002 else None

        live_text = (
            "Threads <#1001>, <#1002>, <#1003>, <#9999>; "
            "users <@2001>, <@!2002>, <@9999>; role <@&3001>, <@&9999>."
        )
        live_resolved = resolve_snowflakes_for_push_preview(live_text, guild=guild, bot=bot)
        self.assertEqual(
            live_resolved,
            "Threads #forge-build-thread, #zero-ops, #cross-guild-alerts, #channel; "
            "users @Zero Lead, @Amos, @user; role @Admins, @role.",
        )

        # Unconfigured MagicMock objects and raising getters must never leak "<MagicMock ...>" or raise
        broken_guild = MagicMock()
        broken_guild.get_channel_or_thread.side_effect = RuntimeError("cache offline")
        broken_guild.get_channel.return_value = MagicMock()  # .name is a MagicMock, not str
        broken_guild.get_member.return_value = MagicMock()   # .display_name / .name are MagicMocks
        broken_guild.get_role.side_effect = ValueError("bad id")
        broken_bot = MagicMock()
        broken_bot.get_channel.return_value = None
        broken_bot.get_user.return_value = MagicMock()
        safe_fallback = resolve_snowflakes_for_push_preview(
            "See <#11> <@22> <@&33>",
            guild=broken_guild,
            bot=broken_bot,
        )
        self.assertEqual(safe_fallback, "See #channel @user @role")
        self.assertNotIn("MagicMock", safe_fallback)

        # Markdown-wrapped snowflakes unwrap before resolution, underscores in resolved names stay intact,
        # GIF lines and fenced code blocks (and tail beyond preview_chars) stay untouched.
        gif_url = "https://tenor.com/view/test-reaction-12345"
        msg = (
            "**<#1002>** update for `<@2001>` and *<@&3001>*:\n"
            f"[GIF]({gif_url})\n"
            "```text\n"
            "Keep raw <#1002> and <@2001> inside code fence\n"
            "```"
        )
        full_preview = strip_markdown_for_push_preview(msg, guild=guild, bot=bot)
        self.assertTrue(full_preview.startswith("#zero-ops update for @Zero Lead and @Admins:"))
        self.assertIn(f"[GIF]({gif_url})", full_preview)
        self.assertIn("Keep raw <#1002> and <@2001> inside code fence", full_preview)

        # Underscores and asterisks inside resolved names are not mangled by markdown rules
        special_preview = strip_markdown_for_push_preview(
            "**<#55>** pinged `<@66>`",
            channel_names={55: "zero_ops_v2"},
            user_names={66: "foo_bar_baz"},
        )
        self.assertEqual(special_preview, "#zero_ops_v2 pinged @foo_bar_baz")

        # Pure snowflake message without markdown still differs from original for initial preview POST
        pure_snowflake = "Deployed to <#1002> by <@2001>."
        pure_preview = strip_markdown_for_push_preview(pure_snowflake, guild=guild, bot=bot)
        self.assertNotEqual(pure_preview, pure_snowflake)
        self.assertEqual(pure_preview, "Deployed to #zero-ops by @Zero Lead.")

    def test_forge_worker_model_default_and_fallback(self):
        """Verify forge.py uses Hydrogen High -> Neon Medium -> Neon High ladder and falls back when a model is rejected."""
        from tools.forge import (
            DEFAULT_WORKER_MODEL,
            ESCALATION_WORKER_MODEL,
            FINAL_ESCALATION_WORKER_MODEL,
            PREFLIGHT_ARCHITECT_MODEL,
            is_unrecognized_model_error,
            resolve_worker_model_fallback,
            resolve_worker_model_for_attempt,
        )

        self.assertEqual(DEFAULT_WORKER_MODEL, "gemini-4-hydrogen-high")
        self.assertEqual(ESCALATION_WORKER_MODEL, "gemini-4-neon-medium")
        self.assertEqual(FINAL_ESCALATION_WORKER_MODEL, "gemini-4-neon-high")
        self.assertEqual(PREFLIGHT_ARCHITECT_MODEL, "gemini-4-neon-medium")

        self.assertEqual(resolve_worker_model_for_attempt(None, attempt=1, max_attempts=3), "gemini-4-hydrogen-high")
        self.assertEqual(resolve_worker_model_for_attempt(None, attempt=2, max_attempts=3), "gemini-4-neon-medium")
        self.assertEqual(resolve_worker_model_for_attempt(None, attempt=3, max_attempts=3), "gemini-4-neon-high")

        err_line = (
            'error: invalid model selection (--model "gemini-3.8-flash-high" --effort ""): '
            "model gemini-3.8-flash-high is not recognized as a known model or custom model in settings"
        )
        self.assertTrue(is_unrecognized_model_error(err_line))
        self.assertFalse(is_unrecognized_model_error("Normal build output"))

        fb1 = resolve_worker_model_fallback("gemini-3.8-flash-high", attempt=1, max_attempts=3)
        self.assertIn(fb1, ("gemini-4-hydrogen-high", "gemini-4-neon-medium", "gemini-4-neon-high"))
        self.assertEqual(fb1, "gemini-4-hydrogen-high")

        fb2 = resolve_worker_model_fallback(
            "gemini-4-hydrogen-high",
            attempt=1,
            max_attempts=3,
            rejected_models={"gemini-3.8-flash-high", "gemini-4-hydrogen-high"},
        )
        self.assertEqual(fb2, "gemini-4-neon-medium")

        fb3 = resolve_worker_model_fallback(
            "gemini-4-neon-medium",
            attempt=3,
            max_attempts=3,
        )
        self.assertEqual(fb3, "gemini-4-neon-high")

        fb4 = resolve_worker_model_fallback(
            "gemini-4-neon-high",
            attempt=3,
            max_attempts=3,
            rejected_models={"gemini-4-hydrogen-high", "gemini-4-neon-medium", "gemini-4-neon-high"},
        )
        self.assertEqual(fb4, "gemini-4-carbon-high")

    def test_forge_circuit_breakers(self):
        """Verify preflight_check_verification_cmd, is_non_retryable_chunk_failure, worktree recovery, and node_modules symlinking."""
        import subprocess
        import tempfile
        from pathlib import Path

        from tools.forge import (
            _ensure_worktree_ui_node_modules,
            _record_worktree_base_head,
            _recover_premature_worktree_commit,
            _resolve_worktree_gitdir,
            is_non_retryable_chunk_failure,
            preflight_check_verification_cmd,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            (wt / "existing.py").write_text("print('ok')\n", encoding="utf-8")

            # 1. preflight_check_verification_cmd
            ok, err = preflight_check_verification_cmd("python3 tools/missing_script.py", wt)
            self.assertFalse(ok)
            self.assertIn("[NON_RETRYABLE_SPEC_ERROR]", err)
            self.assertIn("tools/missing_script.py", err)

            ok_sh, err_sh = preflight_check_verification_cmd("bash scripts/nope.sh --flag", wt)
            self.assertFalse(ok_sh)
            self.assertIn("[NON_RETRYABLE_SPEC_ERROR]", err_sh)

            ok_target, _ = preflight_check_verification_cmd(
                "python3 tools/missing_script.py",
                wt,
                target_files=["tools/missing_script.py"],
            )
            self.assertTrue(ok_target)

            ok_exists, _ = preflight_check_verification_cmd("python3 existing.py", wt)
            self.assertTrue(ok_exists)

            ok_inline, _ = preflight_check_verification_cmd(
                "python3 -c \"print('missing.py')\" && python3 -m py_compile existing.py && sh -ec 'echo hi.sh'",
                wt,
            )
            self.assertTrue(ok_inline)

            # 2. is_non_retryable_chunk_failure
            for msg in (
                "Verification command timed out after 300s:\n...",
                "[NON_RETRYABLE_SPEC_ERROR] Verification script not found: foo.py",
                "Worktree directory does not exist: /tmp/forge-wt-missing",
                "Verification command failed (exit 127):\n/bin/sh: 1: missing: not found",
            ):
                tripped, reason = is_non_retryable_chunk_failure(msg)
                self.assertTrue(tripped, f"Expected circuit breaker to trip for: {msg}")
                self.assertTrue(bool(reason))

            tripped_norm, reason_norm = is_non_retryable_chunk_failure(
                "Verification command failed (exit 1):\nAssertionError: 1 != 2"
            )
            self.assertFalse(tripped_norm)
            self.assertEqual(reason_norm, "")

            # 3. _record_worktree_base_head & _recover_premature_worktree_commit + node_modules symlinking
            main_repo = tmp_path / "repo"
            main_repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(main_repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(main_repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(main_repo), check=True, capture_output=True)
            (main_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (main_repo / "node_modules" / "pkg").mkdir(parents=True)
            (main_repo / "frontend" / "node_modules" / "ui-pkg").mkdir(parents=True)
            (main_repo / "frontend" / "index.ts").write_text("export const a = 1;\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py", "frontend/index.ts"], cwd=str(main_repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(main_repo), check=True, capture_output=True)

            wt_git = tmp_path / "wt_git"
            subprocess.run(
                ["git", "worktree", "add", "-b", "forge-test-wt", str(wt_git), "HEAD"],
                cwd=str(main_repo),
                check=True,
                capture_output=True,
            )

            self.assertIsNotNone(_resolve_worktree_gitdir(wt_git))
            self.assertTrue(_ensure_worktree_ui_node_modules(wt_git))
            self.assertTrue((wt_git / "node_modules").is_symlink())
            self.assertTrue((wt_git / "frontend" / "node_modules").is_symlink())

            base_sha = _record_worktree_base_head(wt_git)
            self.assertTrue(bool(base_sha))
            st_clean = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(wt_git),
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(st_clean.stdout.strip(), "")

            # No premature commit yet -> returns False
            self.assertFalse(_recover_premature_worktree_commit(wt_git))

            # Simulate worker prematurely committing inside worktree
            (wt_git / "app.py").write_text("x = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(wt_git), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "premature worker commit"], cwd=str(wt_git), check=True, capture_output=True)

            self.assertTrue(_recover_premature_worktree_commit(wt_git))
            head_after = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(wt_git),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(head_after, base_sha)

            st_recovered = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(wt_git),
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("app.py", st_recovered.stdout)
            self.assertFalse(_recover_premature_worktree_commit(wt_git))


class TestBridgeTurnHoldRace(unittest.IsolatedAsyncioTestCase):
    async def test_result_event_does_not_hold_stream_on_unflushed_tool_output_pending(self):
        """Verify result event with substantive response and tasks=0 finishes cleanly even if transcript says tool_output_pending."""
        from unittest.mock import AsyncMock

        from tools.bridge_engine import TurnCoordinator
        from tools.bridge_stream import AgyStreamParser

        coord = TurnCoordinator(
            channel_id=1542081375287640084,
            prompt="Check status",
            mode="home",
            reply_target=MagicMock(),
            status_msg=None,
            conv_id="conv-race-123",
        )
        coord.turn_start_time = 100.0

        lines = [
            b'{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command"}}\n',
            b'{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"All services are healthy and verified.","state":"DONE"}}\n',
            b'{"event":"result","result":{"conversation_id":"conv-race-123","status":"DONE","response":"All services are healthy and verified."}}\n',
        ]
        line_iter = iter(lines)
        reader = AsyncMock()
        reader.readline = AsyncMock(side_effect=lambda: next(line_iter, b""))

        parser = AgyStreamParser(conv_id="conv-race-123")
        timer = MagicMock()
        proc = MagicMock()
        proc.pid = 4321

        with (
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
            patch(
                "tools.bridge_engine.check_transcript_turn_status",
                return_value={
                    "is_complete": False,
                    "content": None,
                    "has_active_tool": True,
                    "reason": "tool_output_pending",
                    "step_index": 4,
                },
            ),
            patch("tools.bridge_engine.set_channel_session_id"),
        ):
            out = await coord.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={"live_status_ticker_enabled": False, "auto_thread_escalation_enabled": False},
            )

        self.assertEqual(out, "All services are healthy and verified.")
        self.assertIsNotNone(coord.result_received_at)

    def test_parse_interactive_choices_suppress_reload_strips_tag_and_filters(self):
        """Verify suppress_reload=True filters reload options and strips [CHOICES:] even when all choices are suppressed."""
        from tools.bridge_formatting import parse_interactive_choices

        mixed = "Build completed.\n\n[CHOICES: Reload Bridge In-Place | View Logs]"
        clean_mixed, view_mixed = parse_interactive_choices(
            mixed,
            quick_choice_view_cls=lambda choices, callback_fn: (choices, callback_fn),
            button_choice_fn="cb",
            suppress_reload=True,
        )
        self.assertEqual(clean_mixed, "Build completed.")
        self.assertEqual(view_mixed, (["View Logs"], "cb"))

        reload_only = "Reload armed.\n\n[CHOICES: Reload Bridge In-Place | reload now]"
        called = []
        clean_only, view_only = parse_interactive_choices(
            reload_only,
            quick_choice_view_cls=lambda choices, callback_fn: called.append(choices) or choices,
            button_choice_fn="cb",
            suppress_reload=True,
        )
        self.assertEqual(clean_only, "Reload armed.")
        self.assertIsNone(view_only)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()



