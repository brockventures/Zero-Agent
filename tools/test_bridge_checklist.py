"""
test_bridge_checklist.py — Unit tests for Discord Components V2 Live Subtask Checklist Cards.
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

worktree_root = str(Path(__file__).resolve().parent.parent)
if worktree_root not in sys.path:
    sys.path.insert(0, worktree_root)

import tools.bridge_checklist as bridge_checklist_mod
from tools.bridge_checklist import (
    ACCENT_COLOR_ACTIVE,
    ACCENT_COLOR_DONE,
    ACCENT_COLOR_FAILED,
    ACCENT_COLOR_INTERRUPTED,
    ACCENT_COLOR_MIGRATED,
    ACCENT_COLOR_PARTIAL,
    ACCENT_COLOR_RETRY,
    MAX_V2_COMPONENTS,
    MAX_V2_CONTENT_CHARS,
    ChecklistCardController,
    ChecklistStep,
    ChecklistTracker,
    _count_v2_components,
    build_checklist_layout_view,
    build_checklist_push_preview,
    build_interrupted_checklist_view,
    extract_update_steps_payload,
    format_step_duration,
    is_internal_silent_envelope,
    sanitize_checklist_title,
    sanitize_step_title,
)


def _extract_view_texts(view: discord.ui.LayoutView) -> list[str]:
    texts: list[str] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
    return texts


class TestChecklistDurationAndExtraction(unittest.TestCase):
    def test_format_step_duration(self):
        self.assertEqual(format_step_duration(0), "0s")
        self.assertEqual(format_step_duration(-3.2), "0s")
        self.assertEqual(format_step_duration(42.4), "42s")
        self.assertEqual(format_step_duration(60), "1m")
        self.assertEqual(format_step_duration(80), "1m 20s")
        self.assertEqual(format_step_duration(3600), "1h")
        self.assertEqual(format_step_duration(3720), "1h 2m")

    def test_extract_step_update_tool_info_parameters(self):
        ev = {
            "type": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_info": {
                    "name": "default_api:update_steps",
                    "parameters": {
                        "steps": [
                            {"title": "Read config", "status": "done"},
                            {"title": "Run tests", "status": "in_progress"},
                        ]
                    },
                },
            },
        }
        steps = extract_update_steps_payload(ev)
        self.assertEqual(
            steps,
            [
                {"title": "Read config", "status": "done"},
                {"title": "Run tests", "status": "in_progress"},
            ],
        )

    def test_extract_top_level_tool_events_and_json_string_variants(self):
        for ev_type in ("tool", "tool_call", "tool_use"):
            for param_key in ("parameters", "arguments", "args", "input"):
                ev = {
                    "event": ev_type,
                    "tool_name": "update_steps",
                    param_key: json.dumps(
                        {"steps": [{"title": "Verify build", "status": "in-progress"}]}
                    ),
                }
                steps = extract_update_steps_payload(ev)
                self.assertEqual(
                    steps,
                    [{"title": "Verify build", "status": "in_progress"}],
                    f"Failed for {ev_type}/{param_key}",
                )

    def test_extract_rejects_unrelated_or_empty_events(self):
        self.assertIsNone(extract_update_steps_payload("not a dict"))  # type: ignore[arg-type]
        self.assertIsNone(extract_update_steps_payload({}))
        self.assertIsNone(
            extract_update_steps_payload(
                {
                    "type": "step_update",
                    "step_update": {
                        "tool_name": "not_update_steps",
                        "parameters": {"steps": [{"title": "X", "status": "pending"}]},
                    },
                }
            )
        )
        self.assertIsNone(
            extract_update_steps_payload(
                {
                    "type": "step_update",
                    "step_update": {
                        "tool_name": "update_steps",
                        "parameters": {"steps": []},
                    },
                }
            )
        )
        self.assertIsNone(
            extract_update_steps_payload(
                {
                    "type": "step_update",
                    "step_update": {
                        "tool_name": "update_steps",
                        "parameters": "{bad json",
                    },
                }
            )
        )


class TestChecklistTracker(unittest.TestCase):
    def test_apply_steps_preserves_timing_and_detects_changes(self):
        tracker = ChecklistTracker(turn_start_time=1000.0)

        changed = tracker.apply_steps(
            [
                {"title": "  Inspect Logs  ", "status": "in-progress"},
                {"title": "Patch Bug", "status": "pending"},
                {"title": "Quick Check", "status": "done"},
            ],
            now=1005.0,
        )
        self.assertTrue(changed)
        self.assertEqual(tracker.steps[0].started_at, 1005.0)
        self.assertIsNone(tracker.steps[0].completed_at)
        self.assertIsNone(tracker.steps[1].started_at)
        self.assertEqual(tracker.steps[2].started_at, 1005.0)
        self.assertEqual(tracker.steps[2].completed_at, 1005.0)

        # Identical snapshot (even with different casing/whitespace) returns False
        changed_same = tracker.apply_steps(
            [
                {"title": "Inspect Logs", "status": "in_progress"},
                {"title": "Patch Bug", "status": "pending"},
                {"title": "Quick Check", "status": "done"},
            ],
            now=1010.0,
        )
        self.assertFalse(changed_same)

        # Case-insensitive trimmed matching preserves started_at on transition to done
        changed_next = tracker.apply_steps(
            [
                {"title": "inspect logs", "status": "done"},
                {"title": "Patch Bug", "status": "in progress"},
                {"title": "Quick Check", "status": "done"},
            ],
            now=1047.0,
        )
        self.assertTrue(changed_next)
        self.assertEqual(tracker.steps[0].started_at, 1005.0)
        self.assertEqual(tracker.steps[0].completed_at, 1047.0)
        self.assertEqual(tracker.steps[1].started_at, 1047.0)
        self.assertEqual(tracker.steps[2].completed_at, 1005.0)

    def test_finalize_clean_partial_failed_and_timeout(self):
        # Clean exit transitions remaining in_progress -> done
        t_clean = ChecklistTracker(turn_start_time=100.0)
        t_clean.apply_steps(
            [
                {"title": "Step 1", "status": "done"},
                {"title": "Step 2", "status": "in_progress"},
                {"title": "Step 3", "status": "skipped"},
            ],
            now=110.0,
        )
        self.assertTrue(t_clean.finalize(now=150.0))
        self.assertTrue(t_clean.finalized)
        self.assertEqual(t_clean.final_state, "done")
        self.assertEqual(t_clean.steps[1].status, "done")
        self.assertEqual(t_clean.steps[1].completed_at, 150.0)
        # Idempotent second finalize
        self.assertFalse(t_clean.finalize(now=200.0))
        # Post-finalize apply_steps ignored
        self.assertFalse(t_clean.apply_steps([{"title": "New", "status": "pending"}], now=210.0))

        # Partial exit when pending steps remain
        t_partial = ChecklistTracker(turn_start_time=100.0)
        t_partial.apply_steps(
            [
                {"title": "Step 1", "status": "done"},
                {"title": "Step 2", "status": "pending"},
            ],
            now=110.0,
        )
        t_partial.finalize(now=120.0)
        self.assertEqual(t_partial.final_state, "partial")

        # Failed exit transitions in_progress -> failed
        t_fail = ChecklistTracker(turn_start_time=100.0)
        t_fail.apply_steps([{"title": "Deploy", "status": "in_progress"}], now=110.0)
        t_fail.finalize(now=130.0, failed=True)
        self.assertEqual(t_fail.final_state, "failed")
        self.assertEqual(t_fail.steps[0].status, "failed")

        # Timeout transitions in_progress -> failed and sets final_state='timed_out'
        t_to = ChecklistTracker(turn_start_time=100.0)
        t_to.apply_steps([{"title": "Wait", "status": "in_progress"}], now=110.0)
        t_to.finalize(now=220.0, timed_out=True)
        self.assertEqual(t_to.final_state, "timed_out")
        self.assertEqual(t_to.steps[0].status, "failed")


class TestChecklistLayoutView(unittest.TestCase):
    def test_build_layout_view_formatting_and_accent_colors(self):
        tracker = ChecklistTracker(turn_start_time=1700000000.0)
        tracker.apply_steps(
            [
                {"title": "Load config", "status": "done"},
                {"title": "Run migration", "status": "in_progress"},
                {"title": "Verify health", "status": "pending"},
                {"title": "Optional lint", "status": "skipped"},
                {"title": "Smoke test", "status": "failed"},
            ],
            now=1700000010.0,
        )
        # Simulate step 1 duration = 42s
        tracker.steps[0].started_at = 1700000000.0
        tracker.steps[0].completed_at = 1700000042.0
        tracker.steps[4].started_at = 1700000005.0
        tracker.steps[4].completed_at = 1700000010.0

        view = build_checklist_layout_view(
            tracker,
            title="Database Migration Rollout",
            current_action="Running alembic upgrade",
            now=1700000050.0,
        )
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertIsNone(view.timeout)
        self.assertLessEqual(view.total_children_count, MAX_V2_COMPONENTS)

        container = next(c for c in view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(container.accent_color, ACCENT_COLOR_ACTIVE)

        texts = _extract_view_texts(view)
        joined = "\n".join(texts)
        self.assertNotIn("## ", joined)
        self.assertNotIn("Database Migration Rollout", joined)
        expected_step_block = (
            "✅ Load config · *42s*\n"
            "🔄 **Run migration** · *40s*\n"
            "-# ○ Verify health\n"
            "-# ⏭️ ~~Optional lint~~\n"
            "❌ **Smoke test** · *5s*"
        )
        self.assertEqual(texts[0], expected_step_block)
        self.assertIn("✅ Load config · *42s*", joined)
        self.assertIn("🔄 **Run migration** · *40s*", joined)
        self.assertIn("-# ○ Verify health", joined)
        self.assertIn("-# ⏭️ ~~Optional lint~~", joined)
        self.assertIn("❌ **Smoke test** · *5s*", joined)
        self.assertEqual(texts[-1], "-# In Progress · 1/5 · 50s")
        self.assertNotIn(":R>", joined)
        # Explicit mode omits raw current_action when state_override is None
        self.assertNotIn("Running alembic upgrade", joined)
        seps = [item for item in view.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps), 1)

        # state_override retains current_action subtitle just before the bottom separator
        migrated_view = build_checklist_layout_view(
            tracker,
            title="Database Migration Rollout",
            current_action="Continued in thread",
            now=1700000050.0,
            state_override="Continued in Thread",
        )
        migrated_texts = _extract_view_texts(migrated_view)
        migrated_joined = "\n".join(migrated_texts)
        self.assertNotIn("## ", migrated_joined)
        self.assertEqual(migrated_texts[0], expected_step_block)
        self.assertEqual(migrated_texts[-2], "-# Continued in thread")
        self.assertEqual(
            migrated_texts[-1], "-# Continued in Thread · 1/5 · 50s"
        )
        self.assertNotIn(":R>", migrated_joined)

        # Finalized states and accent colors
        t_done = ChecklistTracker(turn_start_time=1000.0)
        t_done.apply_steps([{"title": "A", "status": "done"}], now=1010.0)
        t_done.finalize(now=1080.0)
        v_done = build_checklist_layout_view(t_done, "Done Card", now=1080.0)
        c_done = next(c for c in v_done.children if isinstance(c, discord.ui.Container))
        self.assertEqual(c_done.accent_color, ACCENT_COLOR_DONE)
        done_texts = _extract_view_texts(v_done)
        done_joined = "\n".join(done_texts)
        self.assertNotIn("## ", done_joined)
        self.assertTrue(done_texts[0].startswith("✅ A"))
        self.assertNotIn("1/1", done_joined)
        self.assertEqual(done_texts[-1], "-# Completed · 1m 20s · <t:1080:t>")
        self.assertNotIn(":R>", done_joined)

        t_partial = ChecklistTracker(turn_start_time=1000.0)
        t_partial.apply_steps(
            [{"title": "A", "status": "done"}, {"title": "B", "status": "pending"}], now=1010.0
        )
        t_partial.finalize(now=1020.0)
        v_partial = build_checklist_layout_view(t_partial, "Partial Card", now=1020.0)
        c_partial = next(c for c in v_partial.children if isinstance(c, discord.ui.Container))
        self.assertEqual(c_partial.accent_color, ACCENT_COLOR_PARTIAL)
        partial_texts = _extract_view_texts(v_partial)
        partial_joined = "\n".join(partial_texts)
        self.assertTrue(partial_texts[0].startswith("✅ A"))
        self.assertIn("-# ○ B", partial_texts[0])
        self.assertEqual(
            partial_texts[-1],
            "-# Partially Completed · 1/2 · 20s · <t:1020:t>",
        )
        self.assertNotIn(":R>", partial_joined)

        t_fail = ChecklistTracker(turn_start_time=1000.0)
        t_fail.apply_steps([{"title": "A", "status": "in_progress"}], now=1010.0)
        t_fail.finalize(now=1020.0, failed=True)
        v_fail = build_checklist_layout_view(t_fail, "Failed Card", now=1020.0)
        c_fail = next(c for c in v_fail.children if isinstance(c, discord.ui.Container))
        self.assertEqual(c_fail.accent_color, ACCENT_COLOR_FAILED)
        fail_texts = _extract_view_texts(v_fail)
        fail_joined = "\n".join(fail_texts)
        self.assertTrue(fail_texts[0].startswith("❌ **A**"))
        self.assertNotIn("1/1", fail_joined)
        self.assertEqual(fail_texts[-1], "-# Failed · 20s · <t:1020:t>")
        self.assertNotIn(":R>", fail_joined)

    def test_single_step_hides_count_and_finalized_uses_static_finish_time(self):
        # Single-step active card omits X/1 progress and renders compact duration in footer
        t_single_active = ChecklistTracker(turn_start_time=2000.0)
        t_single_active.apply_steps([{"title": "Solo step", "status": "in_progress"}], now=2005.0)
        v_single_active = build_checklist_layout_view(t_single_active, "Single Active", now=2010.0)
        single_active_texts = _extract_view_texts(v_single_active)
        self.assertNotIn("## ", "\n".join(single_active_texts))
        self.assertEqual(single_active_texts[0], "🔄 **Solo step** · *5s*")
        self.assertNotIn("/1", "\n".join(single_active_texts))
        self.assertEqual(single_active_texts[-1], "-# In Progress · 10s")
        self.assertNotIn(":R>", "\n".join(single_active_texts))

        # Single-step finalized card uses finalized_at (not fallback now) for <t:...:t>
        t_single_active.finalize(now=2045.0)
        v_single_done = build_checklist_layout_view(t_single_active, "Single Done", now=2099.0)
        single_done_texts = _extract_view_texts(v_single_done)
        self.assertNotIn("## ", "\n".join(single_done_texts))
        self.assertTrue(single_done_texts[0].startswith("✅ Solo step"))
        self.assertNotIn("/1", "\n".join(single_done_texts))
        self.assertEqual(
            single_done_texts[-1],
            "-# Completed · 45s · <t:2045:t>",
        )
        self.assertNotIn(":R>", single_done_texts[-1])

        # Multi-step card includes X/Y progress in footer for both active and finalized states
        t_multi = ChecklistTracker(turn_start_time=3000.0)
        t_multi.apply_steps(
            [{"title": "Step 1", "status": "done"}, {"title": "Step 2", "status": "in_progress"}],
            now=3010.0,
        )
        v_multi_active = build_checklist_layout_view(t_multi, "Multi Active", now=3015.0)
        multi_active_texts = _extract_view_texts(v_multi_active)
        self.assertNotIn("## ", "\n".join(multi_active_texts))
        self.assertTrue(multi_active_texts[0].startswith("✅ Step 1"))
        self.assertEqual(multi_active_texts[-1], "-# In Progress · 1/2 · 15s")

        t_multi.finalize(now=3060.0)
        v_multi_done = build_checklist_layout_view(t_multi, "Multi Done", now=3060.0)
        multi_done_texts = _extract_view_texts(v_multi_done)
        self.assertNotIn("## ", "\n".join(multi_done_texts))
        self.assertTrue(multi_done_texts[0].startswith("✅ Step 1"))
        self.assertEqual(
            multi_done_texts[-1],
            "-# Completed · 2/2 · 1m · <t:3060:t>",
        )
        self.assertNotIn(":R>", multi_done_texts[-1])

        # Manual finalized tracker without finalized_at falls back cleanly to int(ts)
        t_manual = ChecklistTracker(turn_start_time=4000.0)
        t_manual.apply_steps([{"title": "Manual", "status": "done"}], now=4010.0)
        t_manual.finalized = True
        t_manual.final_state = "done"
        t_manual.finalized_at = None
        v_manual = build_checklist_layout_view(t_manual, "Manual Fallback", now=4030.0)
        manual_texts = _extract_view_texts(v_manual)
        self.assertEqual(manual_texts[-1], "-# Completed · 30s · <t:4030:t>")
        self.assertNotIn(":R>", manual_texts[-1])

    def test_step_cap_and_4000_char_v2_safety(self):
        tracker = ChecklistTracker(turn_start_time=1000.0)
        long_steps = [
            {"title": f"Step {i} " + ("x" * 400), "status": "in_progress"}
            for i in range(1, 21)
        ]
        tracker.apply_steps(long_steps, now=1010.0)
        view = build_checklist_layout_view(
            tracker,
            title="Very Long Title " + ("y" * 300),
            current_action="Very Long Action " + ("z" * 300),
            now=1020.0,
        )
        self.assertLessEqual(view.total_children_count, MAX_V2_COMPONENTS)
        self.assertLessEqual(view.content_length(), 4000)
        joined = "\n".join(_extract_view_texts(view))
        self.assertIn("… and 8 more steps", joined)

    def test_pastel_palette_and_done_means_done_invariant(self):
        self.assertEqual(ACCENT_COLOR_ACTIVE, 0x7AA2F7)
        self.assertEqual(ACCENT_COLOR_DONE, 0x73DACA)
        self.assertEqual(ACCENT_COLOR_PARTIAL, 0xE0AF68)
        self.assertEqual(ACCENT_COLOR_FAILED, 0xF7768E)
        self.assertEqual(ACCENT_COLOR_MIGRATED, 0x9AA5CE)

        tracker = ChecklistTracker(turn_start_time=1000.0)
        tracker.apply_steps(
            [{"title": "Done step", "status": "done"}, {"title": "Pending step", "status": "pending"}],
            now=1005.0,
        )
        # Simulate inconsistent manual state where finalized='done' despite pending step
        tracker.finalized = True
        tracker.finalized_at = 1010.0
        tracker.final_state = "done"

        view = build_checklist_layout_view(tracker, "Invariant Card", now=1010.0)
        container = next(c for c in view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(container.accent_color, ACCENT_COLOR_PARTIAL)
        joined = "\n".join(_extract_view_texts(view))
        self.assertIn("-# Partially Completed ·", joined)
        self.assertNotIn("-# Completed ·", joined)

    def test_headerless_layout_no_avatar_section_and_single_footer_divider(self):
        tracker_5 = ChecklistTracker(turn_start_time=1000.0)
        tracker_5.apply_steps(
            [{"title": f"Step {i}", "status": "done" if i < 4 else "in_progress"} for i in range(1, 6)],
            now=1005.0,
        )

        # Even with valid avatar_url (backwards-compat arg), no Section/Thumbnail/## header is rendered;
        # all steps are packed into 1 TextDisplay with only 1 separator (footer boundary)
        view_with_avatar = build_checklist_layout_view(
            tracker_5,
            "Polished Card",
            now=1010.0,
            avatar_url="https://cdn.example.com/zero-avatar.png",
        )
        sections = [item for item in view_with_avatar.walk_children() if isinstance(item, discord.ui.Section)]
        thumbnails = [item for item in view_with_avatar.walk_children() if isinstance(item, discord.ui.Thumbnail)]
        seps_5 = [item for item in view_with_avatar.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(sections, [])
        self.assertEqual(thumbnails, [])
        self.assertEqual(len(seps_5), 1)
        self.assertLessEqual(view_with_avatar.total_children_count, MAX_V2_COMPONENTS)
        container_5 = next(c for c in view_with_avatar.children if isinstance(c, discord.ui.Container))
        self.assertEqual(len(container_5.children), 3)
        self.assertIsInstance(container_5.children[0], discord.ui.TextDisplay)
        self.assertTrue(container_5.children[0].content.startswith("✅ Step 1"))
        self.assertEqual(len(container_5.children[0].content.splitlines()), 5)
        self.assertNotIn("## ", "\n".join(_extract_view_texts(view_with_avatar)))

        # 8 steps still pack into 1 TextDisplay + 1 footer boundary separator (4 V2 components total)
        tracker_8 = ChecklistTracker(turn_start_time=1000.0)
        tracker_8.apply_steps([{"title": f"Step {i}", "status": "done"} for i in range(1, 9)], now=1005.0)
        view_8 = build_checklist_layout_view(
            tracker_8, "Eight Steps", now=1010.0, avatar_url="https://cdn.example.com/zero.png"
        )
        seps_8 = [item for item in view_8.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps_8), 1)
        self.assertEqual(_count_v2_components(view_8), 4)

        # 14 steps cap at 12 rendered + overflow line, keeping 1 footer boundary separator (5 V2 components)
        tracker_12 = ChecklistTracker(turn_start_time=1000.0)
        tracker_12.apply_steps([{"title": f"Step {i}", "status": "done"} for i in range(1, 15)], now=1005.0)
        view_12 = build_checklist_layout_view(
            tracker_12, "Twelve Steps", now=1010.0, avatar_url="https://cdn.example.com/zero.png"
        )
        seps_12 = [item for item in view_12.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps_12), 1)
        self.assertEqual(_count_v2_components(view_12), 5)
        self.assertIn("… and 2 more steps", "\n".join(_extract_view_texts(view_12)))

    def test_v2_compact_component_count_and_char_ceiling_caps_steps(self):
        tracker_8 = ChecklistTracker(turn_start_time=1000.0)
        tracker_8.apply_steps(
            [{"title": f"Long Step Title Number {i}", "status": "done"} for i in range(1, 9)],
            now=1005.0,
        )

        # Compact card packs all 8 steps into 1 TextDisplay -> 1 Container + 1 steps block + 1 sep + 1 footer = 4
        full_view = build_checklist_layout_view(
            tracker_8, "Eight Steps", now=1010.0, avatar_url="https://cdn.example.com/zero.png"
        )
        self.assertEqual(_count_v2_components(full_view), 4)

        # Tight MAX_V2_CONTENT_CHARS reduces visible_steps with overflow notice and preserves single separator
        with patch.object(bridge_checklist_mod, "MAX_V2_CONTENT_CHARS", 180):
            capped_view = build_checklist_layout_view(
                tracker_8, "Eight Steps", now=1010.0, avatar_url="https://cdn.example.com/zero.png"
            )
        self.assertLessEqual(capped_view.content_length(), 180)
        self.assertLessEqual(_count_v2_components(capped_view), MAX_V2_COMPONENTS)
        seps_capped = [item for item in capped_view.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps_capped), 1)
        capped_joined = "\n".join(_extract_view_texts(capped_view))
        self.assertIn("… and ", capped_joined)
        self.assertNotIn("Long Step Title Number 8", capped_joined)

        # Even when max_steps falls all the way to 0, never emit an empty TextDisplay(content="")
        with patch.object(bridge_checklist_mod, "MAX_V2_CONTENT_CHARS", 40):
            fallback_view = build_checklist_layout_view(tracker_8, "Eight Steps", now=1010.0)
        fallback_texts = _extract_view_texts(fallback_view)
        self.assertTrue(all(t != "" for t in fallback_texts))
        self.assertIn("… and 8 more steps", "\n".join(fallback_texts))

    def test_dead_auto_step_code_removed(self):
        self.assertFalse(hasattr(ChecklistTracker, "record_auto_step"))
        self.assertFalse(hasattr(ChecklistCardController, "ingest_tool_action"))
        self.assertFalse(hasattr(bridge_checklist_mod, "_clean_auto_step_label"))
        self.assertFalse(hasattr(bridge_checklist_mod, "_IGNORED_AUTO_STEP_LABELS"))
        ctrl = ChecklistCardController(title="Explicit Only")
        self.assertFalse(hasattr(ctrl, "allow_auto_tool_steps"))

    def test_build_interrupted_checklist_view(self):
        view = build_interrupted_checklist_view(
            "[System Time & Timezone]: 10:00 AM PT\n\nDeploy backup monitor",
            reason="Host container restarted",
            now=1700000123.0,
            avatar_url="https://cdn.example.com/zero.png",
        )
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertIsNone(view.timeout)
        self.assertLessEqual(_count_v2_components(view), MAX_V2_COMPONENTS)
        self.assertLessEqual(view.content_length(), MAX_V2_CONTENT_CHARS)
        container = next(c for c in view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(container.accent_color, ACCENT_COLOR_INTERRUPTED)
        extracted = _extract_view_texts(view)
        texts = "\n".join(extracted)
        self.assertNotIn("## ", texts)
        self.assertNotIn("System Time", texts)
        self.assertNotIn("Deploy Backup Monitor", texts)
        self.assertEqual(
            extracted,
            [
                "⚠️ Host container restarted",
                "-# Interrupted · <t:1700000123:t>",
            ],
        )
        seps = [item for item in view.walk_children() if isinstance(item, discord.ui.Separator)]
        self.assertEqual(len(seps), 1)
        sections = [item for item in view.walk_children() if isinstance(item, discord.ui.Section)]
        self.assertEqual(sections, [])
        thumbs = [item for item in view.walk_children() if isinstance(item, discord.ui.Thumbnail)]
        self.assertEqual(thumbs, [])


class TestChecklistCardController(unittest.IsolatedAsyncioTestCase):
    def _make_step_event(self, steps: list[dict[str, str]]) -> dict:
        return {
            "type": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "update_steps",
                "tool_info": {"parameters": {"steps": steps}},
            },
        }

    async def test_disabled_controller_is_noop(self):
        ctrl = ChecklistCardController(prompt="Fix the nginx proxy", enabled=False)
        target = MagicMock()
        target.reply = AsyncMock()
        self.assertFalse(ctrl.ingest_event(self._make_step_event([{"title": "A", "status": "pending"}])))
        updated, consumed = await ctrl.sync_card(target, status_msg=MagicMock())
        self.assertEqual((updated, consumed), (False, False))
        self.assertFalse(await ctrl.finalize())
        target.reply.assert_not_called()

    async def test_initial_post_consumes_status_msg_and_throttles_edits(self):
        ctrl = ChecklistCardController(
            prompt="Investigate docker bridge failure",
            enabled=True,
            min_edit_interval=1.5,
            turn_start_time=500.0,
            push_preview_enabled=False,
        )
        self.assertEqual(ctrl.tracker.turn_start_time, 500.0)
        self.assertTrue(bool(ctrl.title))

        sent_msg = MagicMock()
        sent_msg.edit = AsyncMock()
        target = MagicMock()
        target.reply = AsyncMock(return_value=sent_msg)
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()

        # Before any steps exist, sync_card does nothing and leaves status_msg intact
        self.assertEqual(await ctrl.sync_card(target, status_msg=status_msg, now=501.0), (False, False))
        status_msg.delete.assert_not_called()

        # First step event arrives
        self.assertTrue(
            ctrl.ingest_event(
                self._make_step_event(
                    [
                        {"title": "Check logs", "status": "in_progress"},
                        {"title": "Restart service", "status": "pending"},
                    ]
                ),
                now=502.0,
            )
        )
        updated, consumed = await ctrl.sync_card(target, status_msg=status_msg, now=502.0)
        self.assertEqual((updated, consumed), (True, True))
        target.reply.assert_awaited_once()
        reply_kwargs = target.reply.call_args.kwargs
        self.assertIn("view", reply_kwargs)
        self.assertNotIn("content", reply_kwargs)
        self.assertNotIn("embeds", reply_kwargs)
        self.assertIsInstance(reply_kwargs["view"], discord.ui.LayoutView)
        status_msg.delete.assert_awaited_once()

        # Step updates within throttle window are deferred unless force=True
        ctrl.ingest_event(
            self._make_step_event(
                [
                    {"title": "Check logs", "status": "done"},
                    {"title": "Restart service", "status": "in_progress"},
                ]
            ),
            now=502.5,
        )
        self.assertEqual(await ctrl.sync_card(target, now=502.5), (False, False))
        sent_msg.edit.assert_not_called()

        # Once min_edit_interval elapses, edit fires with updated view
        self.assertEqual(await ctrl.sync_card(target, now=504.0), (True, False))
        sent_msg.edit.assert_awaited_once()
        self.assertNotIn("content", sent_msg.edit.call_args.kwargs)

        # Force edit works even inside throttle window
        ctrl.ingest_event(
            self._make_step_event(
                [
                    {"title": "Check logs", "status": "done"},
                    {"title": "Restart service", "status": "done"},
                ]
            ),
            now=504.2,
        )
        self.assertEqual(await ctrl.sync_card(target, force=True, now=504.2), (True, False))
        self.assertEqual(sent_msg.edit.await_count, 2)

        # Finalize forces final edit
        self.assertTrue(await ctrl.finalize(now=505.0))
        self.assertTrue(ctrl.tracker.finalized)
        self.assertEqual(ctrl.tracker.final_state, "done")
        self.assertEqual(sent_msg.edit.await_count, 3)

    async def test_send_fallback_and_error_resilience(self):
        ctrl = ChecklistCardController(
            title="Thread Fallback Test",
            turn_start_time=100.0,
            push_preview_enabled=False,
        )
        ctrl.ingest_event(self._make_step_event([{"title": "Step 1", "status": "in_progress"}]), now=101.0)

        # Thread-like target without .reply falls back to .send
        thread_msg = MagicMock()
        thread_msg.edit = AsyncMock(side_effect=RuntimeError("Discord 500"))
        thread_target = MagicMock(spec=["send"])
        thread_target.send = AsyncMock(return_value=thread_msg)

        status_msg = MagicMock()
        status_msg.delete = AsyncMock(side_effect=RuntimeError("Already deleted"))

        updated, consumed = await ctrl.sync_card(thread_target, status_msg=status_msg, now=101.0)
        self.assertEqual((updated, consumed), (True, True))
        thread_target.send.assert_awaited_once()

        # Finalize handles edit error cleanly without raising
        self.assertFalse(await ctrl.finalize(failed=True, now=110.0))
        self.assertEqual(ctrl.tracker.final_state, "failed")

    async def test_detach_for_thread_migration(self):
        ctrl = ChecklistCardController(
            title="Escalation Card",
            turn_start_time=200.0,
            push_preview_enabled=False,
        )
        ctrl.ingest_event(
            self._make_step_event(
                [
                    {"title": "Initial triage", "status": "done"},
                    {"title": "Deep analysis", "status": "in_progress"},
                ]
            ),
            now=205.0,
        )
        root_msg = MagicMock()
        root_msg.edit = AsyncMock()
        root_target = MagicMock()
        root_target.reply = AsyncMock(return_value=root_msg)

        await ctrl.sync_card(root_target, now=205.0)
        self.assertIs(ctrl.message, root_msg)
        self.assertIsNotNone(ctrl._tick_task)

        detached = await ctrl.detach_for_thread_migration(now=206.0)
        self.assertTrue(detached)
        self.assertIsNone(ctrl.message)
        self.assertIsNone(ctrl._tick_task)
        self.assertFalse(ctrl.tracker.finalized)
        root_msg.edit.assert_awaited_once()
        migrated_view = root_msg.edit.call_args.kwargs["view"]
        migrated_container = next(
            c for c in migrated_view.children if isinstance(c, discord.ui.Container)
        )
        self.assertEqual(migrated_container.accent_color, ACCENT_COLOR_MIGRATED)
        self.assertIn("Continued in Thread", "\n".join(_extract_view_texts(migrated_view)))

        # Posting into new thread immediately creates a fresh active card
        thread_msg = MagicMock()
        thread_msg.edit = AsyncMock()
        thread_target = MagicMock(spec=["send"])
        thread_target.send = AsyncMock(return_value=thread_msg)

        updated, consumed = await ctrl.sync_card(thread_target, now=206.5)
        self.assertEqual((updated, consumed), (True, False))
        self.assertIs(ctrl.message, thread_msg)
        self.assertIsNotNone(ctrl._tick_task)
        thread_target.send.assert_awaited_once()
        self.assertTrue(await ctrl.finalize(now=207.0))
        self.assertIsNone(ctrl._tick_task)

    async def test_avatar_forwarding_on_explicit_steps_and_finalize(self):
        ctrl = ChecklistCardController(
            title="Explicit Avatar Card",
            turn_start_time=2000.0,
            min_edit_interval=0.0,
            avatar_url="https://cdn.example.com/avatar.png",
            push_preview_enabled=False,
        )
        target = MagicMock()
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target.reply = AsyncMock(return_value=card_msg)

        # Does not render before explicit update_steps arrives
        self.assertFalse(ctrl.should_render(now=2000.5))
        self.assertEqual(await ctrl.sync_card(target, now=2000.5), (False, False))
        target.reply.assert_not_called()

        # Explicit update_steps renders headerless card cleanly (accepts avatar_url for compat without Thumbnail/Section)
        self.assertTrue(
            ctrl.ingest_event(
                self._make_step_event([{"title": "Verify build", "status": "in_progress"}]),
                now=2001.0,
            )
        )
        self.assertTrue(ctrl.should_render(now=2001.0))
        self.assertEqual(await ctrl.sync_card(target, now=2001.0), (True, False))
        posted_view = target.reply.call_args.kwargs["view"]
        thumbs = [item for item in posted_view.walk_children() if isinstance(item, discord.ui.Thumbnail)]
        self.assertEqual(thumbs, [])
        posted_texts = _extract_view_texts(posted_view)
        self.assertTrue(posted_texts[0].startswith("🔄 **Verify build**"))
        self.assertNotIn("## ", "\n".join(posted_texts))

        # Finalize preserves headerless footer layout on final edit
        self.assertTrue(await ctrl.finalize(now=2002.5))
        final_view = card_msg.edit.call_args.kwargs["view"]
        final_thumbs = [item for item in final_view.walk_children() if isinstance(item, discord.ui.Thumbnail)]
        self.assertEqual(final_thumbs, [])
        final_texts = _extract_view_texts(final_view)
        self.assertRegex(final_texts[-1], r"^-# Completed · \d+s · <t:2002:t>$")

    async def test_silent_envelope_suppression_survives_set_enabled(self):
        silent_ctrl = ChecklistCardController(
            prompt="[FORGE BUILD FAILURE ENVELOPE]\nSome stacktrace",
            enabled=True,
        )
        self.assertTrue(silent_ctrl._suppressed_by_envelope)
        self.assertFalse(silent_ctrl.enabled)
        silent_ctrl.set_enabled(True)
        self.assertFalse(silent_ctrl.enabled)

        normal_ctrl = ChecklistCardController(prompt="Check nginx proxy", enabled=True)
        self.assertFalse(normal_ctrl._suppressed_by_envelope)
        self.assertTrue(normal_ctrl.enabled)
        normal_ctrl.set_enabled(False)
        self.assertFalse(normal_ctrl.enabled)
        normal_ctrl.set_enabled(True)
        self.assertTrue(normal_ctrl.enabled)

    async def test_steering_handoff_adopted_sync_and_zero_step_finalize(self):
        # Turn 1 posts a live card
        turn1 = ChecklistCardController(
            prompt="Audit nginx logs",
            min_edit_interval=1.5,
            turn_start_time=100.0,
        )
        turn1.ingest_event(
            self._make_step_event(
                [
                    {"title": "Read access log", "status": "done"},
                    {"title": "Check error patterns", "status": "in_progress"},
                ]
            ),
            now=101.0,
        )
        target = MagicMock()
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target.reply = AsyncMock(return_value=card_msg)
        await turn1.sync_card(target, now=101.0)

        # Mid-turn steer pauses spinners with 'Updating Plan' and returns (msg, steps)
        msg, inherited_steps = await turn1.prepare_for_steering(now=102.0)
        self.assertIs(msg, card_msg)
        self.assertIsNone(turn1.message)
        self.assertEqual(len(inherited_steps), 2)
        steer_view = card_msg.edit.call_args.kwargs["view"]
        steer_texts = "\n".join(_extract_view_texts(steer_view))
        self.assertIn("-# Updating Plan", steer_texts)
        self.assertIn("Updating plan with new instructions", steer_texts)
        self.assertIn("⏸️ **Check error patterns**", steer_texts)

        # prepare_for_steering when no message was posted returns (None, steps)
        no_msg_ctrl = ChecklistCardController(prompt="No card yet")
        self.assertEqual(await no_msg_ctrl.prepare_for_steering(), (None, []))

        # Turn 2 adopts (msg, inherited_steps): first sync bypasses throttle and updates title + steps in-place
        turn2 = ChecklistCardController(
            prompt="Verify DNS failover rules",
            min_edit_interval=10.0,
            turn_start_time=102.5,
            message=msg,
            inherited_steps=inherited_steps,
        )
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()
        turn2.ingest_event(
            self._make_step_event([{"title": "Inspect CoreDNS config", "status": "in_progress"}]),
            now=102.6,
        )
        updated, consumed = await turn2.sync_card(target, status_msg=status_msg, now=102.6)
        self.assertEqual((updated, consumed), (True, True))
        target.reply.assert_awaited_once()  # Still only the original reply; no duplicate card!
        status_msg.delete.assert_awaited_once()
        adopted_view = card_msg.edit.call_args.kwargs["view"]
        adopted_texts = "\n".join(_extract_view_texts(adopted_view))
        self.assertEqual(turn2.title, "Verify DNS Failover Rules")
        self.assertNotIn("## ", adopted_texts)
        self.assertIn("Inspect CoreDNS config", adopted_texts)
        self.assertNotIn("Updating Plan", adopted_texts)
        self.assertIsNotNone(turn2._tick_task)
        self.assertTrue(await turn2.finalize(now=103.0))
        self.assertIsNone(turn2._tick_task)

        # Case A: Adopted message finalized with ZERO new steps uses inherited_steps cleanly
        card_msg_a = MagicMock()
        card_msg_a.edit = AsyncMock()
        turn_zero_with_inherited = ChecklistCardController(
            prompt="Quick follow-up question",
            turn_start_time=200.0,
            message=card_msg_a,
            inherited_steps=[
                ChecklistStep(title="Read access log", status="done", started_at=190.0, completed_at=195.0),
                ChecklistStep(title="Check error patterns", status="in_progress", started_at=195.0),
            ],
        )
        self.assertTrue(await turn_zero_with_inherited.finalize(now=205.0))
        final_a_view = card_msg_a.edit.call_args.kwargs["view"]
        final_a_container = next(c for c in final_a_view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(final_a_container.accent_color, ACCENT_COLOR_DONE)
        final_a_texts = "\n".join(_extract_view_texts(final_a_view))
        self.assertIn("-# Completed · 2/2 · 5s · <t:205:t>", final_a_texts)
        self.assertIn("✅ Check error patterns", final_a_texts)
        self.assertNotIn("Updating Plan", final_a_texts)

        # Case B: Adopted message finalized with ZERO new steps and NO inherited steps renders clean Completed
        card_msg_b = MagicMock()
        card_msg_b.edit = AsyncMock()
        turn_zero_empty = ChecklistCardController(
            prompt="Quick follow-up question",
            turn_start_time=300.0,
            message=card_msg_b,
            inherited_steps=None,
        )
        self.assertTrue(await turn_zero_empty.finalize(now=310.0))
        final_b_view = card_msg_b.edit.call_args.kwargs["view"]
        final_b_container = next(c for c in final_b_view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(final_b_container.accent_color, ACCENT_COLOR_DONE)
        final_b_texts = "\n".join(_extract_view_texts(final_b_view))
        self.assertNotIn("0/0", final_b_texts)
        self.assertNotIn("0 of 0 completed", final_b_texts)
        self.assertNotIn("Waiting for steps", final_b_texts)
        self.assertIn("-# Task completed.", final_b_texts)
        self.assertIn("-# Completed · 10s · <t:310:t>", final_b_texts)

        # Double steering before new steps arrive preserves inherited_steps
        card_msg_c = MagicMock()
        card_msg_c.edit = AsyncMock()
        turn_double = ChecklistCardController(
            prompt="Steer 2",
            turn_start_time=400.0,
            message=card_msg_c,
            inherited_steps=[ChecklistStep(title="Original step", status="in_progress", started_at=395.0)],
        )
        re_msg, re_steps = await turn_double.prepare_for_steering(now=401.0)
        self.assertIs(re_msg, card_msg_c)
        self.assertEqual([s.title for s in re_steps], ["Original step"])

    async def test_prepare_for_retry_and_in_place_reuse(self):
        ctrl = ChecklistCardController(
            prompt="Run integration checks",
            min_edit_interval=0.0,
            turn_start_time=100.0,
        )
        self.assertIsNone(await ctrl.prepare_for_retry())

        target = MagicMock()
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target.reply = AsyncMock(return_value=card_msg)
        ctrl.ingest_event(
            self._make_step_event([{"title": "Fetch upstream data", "status": "in_progress"}]),
            now=101.0,
        )
        await ctrl.sync_card(target, now=101.0)

        retry_msg = await ctrl.prepare_for_retry(reason="Upstream stream interruption", now=105.0)
        self.assertIs(retry_msg, card_msg)
        self.assertIsNone(ctrl.message)
        retry_view = card_msg.edit.call_args.kwargs["view"]
        retry_container = next(c for c in retry_view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(retry_container.accent_color, ACCENT_COLOR_RETRY)
        retry_texts = "\n".join(_extract_view_texts(retry_view))
        self.assertIn("-# Retrying", retry_texts)
        self.assertIn("-# Upstream stream interruption", retry_texts)
        self.assertIn("⏸️ **Fetch upstream data**", retry_texts)

        # Retry attempt adopts the same message and completes cleanly in-place
        retry_ctrl = ChecklistCardController(
            prompt="Run integration checks",
            min_edit_interval=5.0,
            turn_start_time=105.0,
            message=retry_msg,
        )
        retry_ctrl.ingest_event(
            self._make_step_event([{"title": "Fetch upstream data", "status": "done"}]),
            now=106.0,
        )
        self.assertEqual(await retry_ctrl.sync_card(target, now=106.0), (True, False))
        self.assertTrue(await retry_ctrl.finalize(now=107.0))
        target.reply.assert_awaited_once()
        final_view = card_msg.edit.call_args.kwargs["view"]
        final_container = next(c for c in final_view.children if isinstance(c, discord.ui.Container))
        self.assertEqual(final_container.accent_color, ACCENT_COLOR_DONE)

    async def test_internal_silent_envelope_and_title_sanitization(self):
        self.assertTrue(is_internal_silent_envelope("[FORGE BUILD FAILURE ENVELOPE — id]"))
        self.assertTrue(is_internal_silent_envelope("prefix [SYSTEM REBOOT & STARTUP EVENT] body"))
        self.assertFalse(is_internal_silent_envelope("[FORGE BUILD COMPLETION ENVELOPE]\n**Build Title:** Test"))
        self.assertFalse(is_internal_silent_envelope("Normal user prompt"))
        self.assertFalse(is_internal_silent_envelope(None))

        # Silent envelope disables controller even when enabled=True
        silent_ctrl = ChecklistCardController(
            prompt="[FORGE BUILD FAILURE ENVELOPE]\nSome stacktrace",
            enabled=True,
        )
        self.assertFalse(silent_ctrl.enabled)
        self.assertFalse(
            silent_ctrl.ingest_event(self._make_step_event([{"title": "Retry", "status": "in_progress"}]))
        )
        self.assertFalse(silent_ctrl.should_render())

        # Clean explicit title preserved
        self.assertEqual(sanitize_checklist_title("  Clean Explicit Title  "), "Clean Explicit Title")

        # Contaminated title ignored in favor of sanitized prompt
        contaminated = sanitize_checklist_title(
            "[System Time & Timezone]: Current time is 10:00 AM PT",
            prompt=(
                "[System Time & Timezone]: Current time is Sunday.\n\n"
                "[Bridge Execution Invariant - Strictly Zero Internal Chatter Leaks]:\n"
                "• Never emit interim chatter.\n"
                "• Use update_steps for 3+ steps.\n\n"
                "Audit nginx proxy timeout settings"
            ),
        )
        self.assertNotIn("System Time", contaminated)
        self.assertNotIn("Bridge Execution", contaminated)
        self.assertIn("Nginx", contaminated)

        # FORGE completion envelope extracts **Build Title:** before bracket stripping
        forge_title = sanitize_checklist_title(
            prompt=(
                "[FORGE BUILD COMPLETION ENVELOPE]\n"
                "**Build Title:** Switch Zero Checklist Cards\n"
                "Summary follows."
            )
        )
        self.assertEqual(forge_title, "Switch Zero Checklist Cards")

        # Last [CURRENT USER PROMPT]: / --- END ... --- marker is respected
        sliced_title = sanitize_checklist_title(
            prompt=(
                "[RECENT DISCORD CHANNEL CONTEXT]:\n"
                "Ryan: old message\n"
                "--- END CONTEXT ---\n"
                "[ZERO VAULT ENCLAVE]:\n"
                "• Keep secrets private\n\n"
                "[CURRENT USER PROMPT]:\n"
                "Deploy backup cron monitor"
            )
        )
        self.assertNotIn("RECENT DISCORD", sliced_title)
        self.assertNotIn("ZERO VAULT", sliced_title)
        self.assertIn("Deploy", sliced_title)

        # Header-only prompt falls back to Active Task
        self.assertEqual(
            sanitize_checklist_title(
                prompt="[SYSTEM REBOOT & STARTUP EVENT]\n• Booted at 07:00"
            ),
            "Active Task",
        )

        # Compacted session carry-forward containing an old **Build Title:** must not hijack live prompt
        compacted_prompt = (
            "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n"
            "[FORGE BUILD COMPLETION ENVELOPE]\n"
            "**Build Title:** Polish Ivy V2 Checklist Cards: Static Finish Time & Single-Step Header\n"
            "Summary of prior build.\n"
            "--- END CARRY-FORWARD ---\n"
            "[CURRENT USER PROMPT]:\n"
            "Queue Auto-Reload Card Upgrade"
        )
        compacted_title = sanitize_checklist_title(prompt=compacted_prompt)
        self.assertNotIn("Polish Ivy", compacted_title)
        self.assertEqual(compacted_title, "Queue Auto-Reload Card Upgrade")
        # Passing the compacted prompt as `title` with prompt=None also triggers sanitization
        self.assertEqual(sanitize_checklist_title(compacted_prompt), "Queue Auto-Reload Card Upgrade")

        # Post-compaction FORGE completion envelope still extracts the NEW build title
        post_compaction_forge = sanitize_checklist_title(
            prompt=(
                "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n"
                "**Build Title:** Old Build Header That Must Be Ignored\n"
                "[CURRENT USER PROMPT]:\n"
                "[FORGE BUILD COMPLETION ENVELOPE]\n"
                "**Build Title:** New Active Build Header\n"
                "Completed successfully."
            )
        )
        self.assertEqual(post_compaction_forge, "New Active Build Header")

        # Mid-turn steering prompt extracts clean new directive (and ignores earlier compacted steering blocks)
        steering_prompt = (
            "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n"
            "[NEW DIRECTIVE RECEIVED MID-TURN]:\n"
            '"Old compacted steering directive"\n\n'
            "CRITICAL INSTRUCTIONS FOR REVISED TURN:\n"
            "1. Old rule.\n\n"
            "[USER MID-TURN STEERING UPDATE]\n"
            "[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]:\n"
            '"[CURRENT USER PROMPT]: Audit nginx logs"\n\n'
            "[NEW DIRECTIVE RECEIVED MID-TURN]:\n"
            '"Verify DNS failover rules"\n\n'
            "CRITICAL INSTRUCTIONS FOR REVISED TURN:\n"
            "1. Absorb the new directive immediately.\n"
        )
        steering_title = sanitize_checklist_title(prompt=steering_prompt)
        self.assertNotIn("Old compacted", steering_title)
        self.assertNotIn("Audit", steering_title)
        self.assertNotIn("CRITICAL INSTRUCTIONS", steering_title)
        self.assertEqual(steering_title, "Verify DNS Failover Rules")
        # Passing the mid-turn steering prompt as `title` with prompt=None also sanitizes cleanly
        self.assertEqual(sanitize_checklist_title(steering_prompt), "Verify DNS Failover Rules")

        # Normal prompt after a compacted mid-turn steering block uses [CURRENT USER PROMPT]:
        post_steering_normal = sanitize_checklist_title(
            prompt=(
                "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n"
                "[USER MID-TURN STEERING UPDATE]\n"
                "[NEW DIRECTIVE RECEIVED MID-TURN]:\n"
                '"Old steered task from earlier turn"\n\n'
                "CRITICAL INSTRUCTIONS FOR REVISED TURN:\n"
                "1. Old instruction.\n\n"
                "[CURRENT USER PROMPT]:\n"
                "Check UPS battery status"
            )
        )
        self.assertEqual(post_steering_normal, "Check UPS Battery Status")

        # Ivy upstream escalation + proxy header + mentions + unseen messages + active memory stripped cleanly
        ivy_escalation_prompt = (
            "[System Time & Timezone]: Current time is Sunday, Dec 6, 2026 10:00 AM PT.\n\n"
            "[GIF Cadence Tracker (Channel: 1544953279664889888)]: 2 message(s) since last reaction GIF.\n\n"
            "[ACTIVE MEMORY CONTEXT]:\n"
            "• **[Memory Entry](file:///tmp/mem.md)**: Prior context note.\n\n"
            "--- UNSEEN CHANNEL MESSAGES SINCE LAST TURN (#zero-ops, 1 messages, PT timezone) ---\n"
            "[09:58] Ryan: earlier chat\n"
            "--- END UNSEEN CHANNEL MESSAGES ---\n\n"
            "[UPSTREAM INFRASTRUCTURE ESCALATION FROM IVY (discord-ivy-agent) IN #zero-ops]:\n"
            "Ivy has escalated a shared /opt/zero read-only file bug, hook issue, or host-level blocker. "
            "Verify the root cause, apply and test the fix in /workspace, commit & push to main (which updates /opt/zero live inside Ivy's container), and report the resolution concisely.\n\n"
            "📡 **[Ivy Escalation from #baseball]:**\n"
            "<@123456789012345678> Please fix stale cron lock in <#987654321098765432>"
        )
        ivy_title = sanitize_checklist_title(prompt=ivy_escalation_prompt)
        self.assertNotIn("UPSTREAM", ivy_title.upper())
        self.assertNotIn("Ivy", ivy_title)
        self.assertNotIn("UNSEEN", ivy_title)
        self.assertNotIn("ACTIVE MEMORY", ivy_title)
        self.assertNotIn("123456789012345678", ivy_title)
        self.assertNotIn("987654321098765432", ivy_title)
        self.assertIn("Fix Stale Cron Lock", ivy_title)
        self.assertEqual(sanitize_checklist_title(ivy_escalation_prompt), ivy_title)

        # Nested [USER MID-TURN STEERING UPDATE] with inner unseen block extracts latest directive
        nested_steering_prompt = (
            "[USER MID-TURN STEERING UPDATE]\n"
            "[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]:\n"
            '"[USER MID-TURN STEERING UPDATE]\n'
            "[ORIGINAL IN-FLIGHT TASK BEING EXECUTED]:\n"
            '\"Old initial prompt\"\n'
            "[NEW DIRECTIVE RECEIVED MID-TURN]:\n"
            '\"First steering update\"\n'
            "CRITICAL INSTRUCTIONS FOR REVISED TURN:\n"
            '1. Old rule."\n\n'
            "[NEW DIRECTIVE RECEIVED MID-TURN]:\n"
            '"--- UNSEEN CHANNEL MESSAGES SINCE LAST TURN (#zero-chat, 1 messages, PT timezone) ---\n'
            "[10:01] Ryan: ignore me\n"
            "--- END UNSEEN CHANNEL MESSAGES ---\n"
            "[System Time & Timezone]: Current time is 10:02 AM PT.\n"
            '<@!111222333444555666> Check <@&777888999000111222> Plex container logs"\n\n'
            "CRITICAL INSTRUCTIONS FOR REVISED TURN:\n"
            "1. Absorb the new directive immediately.\n"
        )
        nested_title = sanitize_checklist_title(prompt=nested_steering_prompt)
        self.assertNotIn("First steering", nested_title)
        self.assertNotIn("UNSEEN", nested_title)
        self.assertNotIn("System Time", nested_title)
        self.assertNotIn("111222333444555666", nested_title)
        self.assertNotIn("777888999000111222", nested_title)
        self.assertIn("Plex Container Logs", nested_title)

    async def test_explicit_mode_signature_ignores_changing_current_action(self):
        ctrl = ChecklistCardController(
            title="Explicit Signature Card",
            turn_start_time=1000.0,
            min_edit_interval=0.0,
            push_preview_enabled=False,
        )
        target = MagicMock()
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target.reply = AsyncMock(return_value=card_msg)

        ctrl.ingest_event(
            self._make_step_event([{"title": "Step 1", "status": "in_progress"}]),
            now=1001.0,
        )
        self.assertEqual(
            await ctrl.sync_card(target, current_action="Reading: a.py...", now=1001.0),
            (True, False),
        )
        # Changing current_action without step change should NOT trigger an edit in explicit mode
        self.assertEqual(
            await ctrl.sync_card(target, current_action="Running: pytest...", now=1002.0),
            (False, False),
        )
        card_msg.edit.assert_not_called()
        self.assertTrue(await ctrl.finalize(now=1003.0))
        self.assertIsNone(ctrl._tick_task)

    async def test_live_tick_loop_updates_elapsed_and_cleans_up_on_finalize(self):
        ctrl = ChecklistCardController(
            title="Live Tick Card",
            min_edit_interval=0.0,
            tick_interval=0.03,
            max_tick_duration=5.0,
        )
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target = MagicMock()
        target.reply = AsyncMock(return_value=card_msg)

        self.assertTrue(
            ctrl.ingest_event(
                self._make_step_event([{"title": "Stream logs", "status": "in_progress"}])
            )
        )
        self.assertEqual(await ctrl.sync_card(target), (True, False))
        self.assertIsNotNone(ctrl._tick_task)
        self.assertFalse(ctrl._tick_task.done())

        await asyncio.sleep(0.12)
        self.assertGreaterEqual(card_msg.edit.await_count, 2)

        tick_view = card_msg.edit.call_args.kwargs["view"]
        tick_texts = _extract_view_texts(tick_view)
        self.assertRegex(tick_texts[0], r"^🔄 \*\*Stream logs\*\* · \*\d+s\*$")
        self.assertRegex(tick_texts[-1], r"^-# In Progress · \d+s$")
        self.assertNotIn(":R>", "\n".join(tick_texts))

        self.assertTrue(await ctrl.finalize())
        self.assertIsNone(ctrl._tick_task)
        self.assertTrue(ctrl.tracker.finalized)
        final_texts = _extract_view_texts(card_msg.edit.call_args.kwargs["view"])
        self.assertRegex(final_texts[-1], r"^-# Completed · \d+s · <t:\d+:t>$")

        edits_at_finalize = card_msg.edit.await_count
        await asyncio.sleep(0.06)
        self.assertEqual(card_msg.edit.await_count, edits_at_finalize)

    async def test_tick_respects_min_edit_interval_and_survives_discord_errors(self):
        # Direct tick() respects min_edit_interval
        throttled = ChecklistCardController(
            title="Throttled Tick",
            min_edit_interval=5.0,
            tick_interval=None,
            turn_start_time=1000.0,
            push_preview_enabled=False,
        )
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target = MagicMock()
        target.reply = AsyncMock(return_value=card_msg)

        throttled.ingest_event(
            self._make_step_event([{"title": "Wait", "status": "in_progress"}]),
            now=1000.0,
        )
        await throttled.sync_card(target, now=1000.0)
        self.assertFalse(await throttled.tick(now=1002.0))
        card_msg.edit.assert_not_called()

        self.assertTrue(await throttled.tick(now=1005.0))
        card_msg.edit.assert_awaited_once()
        ticked_texts = _extract_view_texts(card_msg.edit.call_args.kwargs["view"])
        self.assertEqual(ticked_texts[0], "🔄 **Wait** · *5s*")
        self.assertEqual(ticked_texts[-1], "-# In Progress · 5s")
        await throttled.finalize(now=1006.0)

        # Background tick loop catches _DISCORD_OP_ERRORS without dying
        resilient = ChecklistCardController(
            title="Error Resilient Tick",
            min_edit_interval=0.0,
            tick_interval=0.03,
            max_tick_duration=5.0,
            push_preview_enabled=False,
        )
        resilient_msg = MagicMock()
        resilient_msg.edit = AsyncMock(
            side_effect=[RuntimeError("transient 502"), None, None, None, None]
        )
        resilient_target = MagicMock()
        resilient_target.reply = AsyncMock(return_value=resilient_msg)

        resilient.ingest_event(
            self._make_step_event([{"title": "Recover", "status": "in_progress"}])
        )
        await resilient.sync_card(resilient_target)
        await asyncio.sleep(0.12)
        self.assertGreaterEqual(resilient_msg.edit.await_count, 2)
        self.assertIsNotNone(resilient._tick_task)
        self.assertFalse(resilient._tick_task.done())
        self.assertTrue(await resilient.finalize())
        self.assertIsNone(resilient._tick_task)

    async def test_tick_loop_cancels_on_retry_disable_and_max_duration(self):
        # 1. Adopted card starts tick loop in sync_card and cancels on prepare_for_retry
        adopted_msg = MagicMock()
        adopted_msg.edit = AsyncMock()
        retry_ctrl = ChecklistCardController(
            title="Adopted Retry",
            min_edit_interval=0.0,
            tick_interval=0.03,
            message=adopted_msg,
        )
        retry_ctrl.ingest_event(
            self._make_step_event([{"title": "Step A", "status": "in_progress"}])
        )
        self.assertEqual(await retry_ctrl.sync_card(MagicMock()), (True, False))
        tick_task = retry_ctrl._tick_task
        self.assertIsNotNone(tick_task)
        returned_msg = await retry_ctrl.prepare_for_retry()
        self.assertIs(returned_msg, adopted_msg)
        self.assertIsNone(retry_ctrl._tick_task)
        self.assertTrue(tick_task.done())

        # 2. set_enabled(False) cancels active tick task cleanly
        disable_ctrl = ChecklistCardController(
            title="Disable Cancel",
            min_edit_interval=0.0,
            tick_interval=0.03,
        )
        disable_msg = MagicMock()
        disable_msg.edit = AsyncMock()
        disable_target = MagicMock()
        disable_target.reply = AsyncMock(return_value=disable_msg)
        disable_ctrl.ingest_event(
            self._make_step_event([{"title": "Step B", "status": "in_progress"}])
        )
        await disable_ctrl.sync_card(disable_target)
        disabled_task = disable_ctrl._tick_task
        self.assertIsNotNone(disabled_task)
        disable_ctrl.set_enabled(False)
        self.assertIsNone(disable_ctrl._tick_task)
        await asyncio.sleep(0.02)
        self.assertTrue(disabled_task.done())

        # 3. max_tick_duration uses monotonic elapsed time (ignores synthetic historical turn_start_time)
        cap_ctrl = ChecklistCardController(
            title="Max Duration Cap",
            min_edit_interval=0.0,
            tick_interval=0.02,
            max_tick_duration=0.08,
            turn_start_time=100.0,
            push_preview_enabled=False,
        )
        cap_msg = MagicMock()
        cap_msg.edit = AsyncMock()
        cap_target = MagicMock()
        cap_target.reply = AsyncMock(return_value=cap_msg)
        cap_ctrl.ingest_event(
            self._make_step_event([{"title": "Step C", "status": "in_progress"}]),
            now=105.0,
        )
        await cap_ctrl.sync_card(cap_target, now=105.0)
        cap_task = cap_ctrl._tick_task
        self.assertIsNotNone(cap_task)
        await asyncio.sleep(0.14)
        self.assertGreaterEqual(cap_msg.edit.await_count, 1)
        self.assertTrue(cap_task.done())
        self.assertIsNone(cap_ctrl._tick_task)

    def test_build_checklist_push_preview_formatting_and_truncation(self):
        # Empty tracker with blank title returns empty string (not "Active Task")
        empty_tracker = ChecklistTracker(turn_start_time=100.0)
        self.assertEqual(build_checklist_push_preview(empty_tracker, ""), "")
        self.assertEqual(build_checklist_push_preview(empty_tracker, "   "), "")

        # Empty tracker with non-blank title falls back to sanitized title
        self.assertEqual(
            build_checklist_push_preview(empty_tracker, "[System Time]\n\nDeploy **nginx** proxy"),
            "Working on: Deploy Nginx Proxy",
        )

        # Single step omits (1 steps) suffix
        single_tracker = ChecklistTracker(turn_start_time=100.0)
        single_tracker.apply_steps(
            [{"title": "Inspect `bridge_checklist.py`", "status": "in_progress"}]
        )
        self.assertEqual(
            build_checklist_push_preview(single_tracker, "Ignored"),
            "Working on: Inspect bridge_checklist.py",
        )

        # Multi-step picks first in_progress step, strips markdown/links/mentions, keeps (N steps)
        multi_tracker = ChecklistTracker(turn_start_time=100.0)
        multi_tracker.apply_steps(
            [
                {"title": "Read logs", "status": "done"},
                {
                    "title": "## Fix [**proxy** `config`](https://example.com) for <@123456> ~~old~~ #ops",
                    "status": "in_progress",
                },
                {"title": "Run tests", "status": "pending"},
            ]
        )
        self.assertEqual(
            build_checklist_push_preview(multi_tracker, "Fallback"),
            "Working on: Fix proxy config for old ops (3 steps)",
        )

        # No in_progress step falls back to first step title
        pending_tracker = ChecklistTracker(turn_start_time=100.0)
        pending_tracker.apply_steps(
            [
                {"title": "Prepare workspace", "status": "done"},
                {"title": "Verify output", "status": "pending"},
            ]
        )
        self.assertEqual(
            build_checklist_push_preview(pending_tracker),
            "Working on: Prepare workspace (2 steps)",
        )

        # Long step title reserves budget for prefix + (N steps) suffix within 120 chars
        long_tracker = ChecklistTracker(turn_start_time=100.0)
        long_tracker.apply_steps(
            [
                {"title": "A" * 160, "status": "in_progress"},
                {"title": "Step 2", "status": "pending"},
                {"title": "Step 3", "status": "pending"},
                {"title": "Step 4", "status": "pending"},
            ]
        )
        preview = build_checklist_push_preview(long_tracker)
        self.assertLessEqual(len(preview), 120)
        self.assertTrue(preview.startswith("Working on: "))
        self.assertTrue(preview.endswith("… (4 steps)"))

    async def test_push_preview_send_then_upgrade_to_v2(self):
        events: list[tuple[str, tuple, dict]] = []

        async def _reply(*args, **kwargs):
            events.append(("reply", args, kwargs))
            return preview_msg

        async def _edit(*args, **kwargs):
            events.append(("edit", args, kwargs))

        preview_msg = MagicMock()
        preview_msg.edit = AsyncMock(side_effect=_edit)
        target = MagicMock()
        target.reply = AsyncMock(side_effect=_reply)
        status_msg = MagicMock()
        status_msg.delete = AsyncMock()

        ctrl = ChecklistCardController(
            title="Push Preview Card",
            turn_start_time=1000.0,
            tick_interval=None,
        )
        self.assertTrue(ctrl.push_preview_enabled)
        ctrl.ingest_event(
            self._make_step_event(
                [
                    {"title": "Audit **config**", "status": "in_progress"},
                    {"title": "Restart proxy", "status": "pending"},
                ]
            ),
            now=1001.0,
        )
        updated, consumed = await ctrl.sync_card(target, status_msg=status_msg, now=1001.0)
        self.assertEqual((updated, consumed), (True, True))
        self.assertIs(ctrl.message, preview_msg)
        status_msg.delete.assert_awaited_once()

        self.assertEqual([ev[0] for ev in events], ["reply", "edit"])
        self.assertEqual(events[0][1], ("Working on: Audit config (2 steps)",))
        self.assertEqual(events[0][2], {})
        edit_kwargs = events[1][2]
        self.assertIsNone(edit_kwargs["content"])
        self.assertEqual(edit_kwargs["embeds"], [])
        self.assertEqual(edit_kwargs["attachments"], [])
        self.assertIsInstance(edit_kwargs["view"], discord.ui.LayoutView)

    async def test_push_preview_send_fallback_and_minimal_edit_typeerror_fallback(self):
        # Thread target without .reply uses .send(preview), and minimal mock edit(view=...) works
        call_log: list[str] = []

        class MinimalMsg:
            async def edit(self, *, view=None):
                call_log.append("edit_view_only")
                self.last_view = view

        minimal_msg = MinimalMsg()
        thread_target = MagicMock(spec=["send"])
        thread_target.send = AsyncMock(return_value=minimal_msg)

        ctrl = ChecklistCardController(
            title="Minimal Edit Card",
            tick_interval=None,
        )
        ctrl.ingest_event(
            self._make_step_event([{"title": "Run check", "status": "in_progress"}])
        )
        updated, consumed = await ctrl.sync_card(thread_target)
        self.assertEqual((updated, consumed), (True, False))
        self.assertIs(ctrl.message, minimal_msg)
        thread_target.send.assert_awaited_once_with("Working on: Run check")
        self.assertEqual(call_log, ["edit_view_only"])
        self.assertIsInstance(minimal_msg.last_view, discord.ui.LayoutView)

    async def test_push_preview_upgrade_error_deletes_preview_and_falls_back_to_direct_v2(self):
        preview_msg = MagicMock()
        preview_msg.edit = AsyncMock(side_effect=RuntimeError("V2 edit rejected"))
        preview_msg.delete = AsyncMock(side_effect=RuntimeError("Delete also failed"))

        direct_msg = MagicMock()
        direct_msg.edit = AsyncMock()

        target = MagicMock()
        target.reply = AsyncMock(side_effect=[preview_msg, direct_msg])

        ctrl = ChecklistCardController(
            title="Fallback Direct V2",
            tick_interval=0.03,
            min_edit_interval=0.0,
        )
        ctrl.ingest_event(
            self._make_step_event([{"title": "Deploy service", "status": "in_progress"}])
        )
        updated, consumed = await ctrl.sync_card(target)
        self.assertEqual((updated, consumed), (True, False))
        self.assertIs(ctrl.message, direct_msg)
        self.assertEqual(target.reply.await_count, 2)
        self.assertEqual(target.reply.call_args_list[0].args, ("Working on: Deploy service",))
        self.assertIsInstance(target.reply.call_args_list[1].kwargs["view"], discord.ui.LayoutView)
        preview_msg.delete.assert_awaited_once()
        self.assertIsNotNone(ctrl._tick_task)
        self.assertTrue(await ctrl.finalize())
        self.assertIsNone(ctrl._tick_task)

    async def test_push_preview_disabled_posts_v2_directly(self):
        card_msg = MagicMock()
        card_msg.edit = AsyncMock()
        target = MagicMock()
        target.reply = AsyncMock(return_value=card_msg)

        ctrl = ChecklistCardController(
            title="Disabled Preview",
            tick_interval=None,
            push_preview_enabled=False,
        )
        ctrl.ingest_event(
            self._make_step_event([{"title": "Direct V2 step", "status": "in_progress"}])
        )
        updated, consumed = await ctrl.sync_card(target)
        self.assertEqual((updated, consumed), (True, False))
        target.reply.assert_awaited_once()
        self.assertIsInstance(target.reply.call_args.kwargs["view"], discord.ui.LayoutView)
        card_msg.edit.assert_not_called()


class TestChecklistStepSanitizationAndForgeSuppression(unittest.IsolatedAsyncioTestCase):
    def test_sanitize_step_title_strips_paths_extensions_and_calls(self):
        cases = [
            ("Read /workspace/tools/bridge_checklist.py", "Read"),
            ("Update tools/batch_guard.py and config/runtime_rules.json", "Update"),
            ("Inspect batch_guard.py", "Inspect batch_guard"),
            ("Verify runtime_rules.json", "Verify runtime_rules"),
            ("Call extract_update_steps_payload(event)", "Call"),
            ("Update checklist (build_checklist_layout_view(tracker))", "Update checklist"),
            ("Fix bug in .agents/hooks/batch_guard.py:", "Fix bug"),
            ("Check *.py syntax", "Check syntax"),
            ("tools/bridge_checklist.py", "Active step"),
            ("sanitize_step_title(foo())", "Active step"),
            ("Check logs (recent) for read/write Tier 2/3 errors", "Check logs (recent) for read/write Tier 2/3 errors"),
        ]
        for raw, expected in cases:
            self.assertEqual(sanitize_step_title(raw), expected, f"Failed for {raw!r}")

    def test_extract_and_layout_view_sanitize_step_titles(self):
        ev = {
            "type": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_name": "update_steps",
                "tool_info": {
                    "parameters": {
                        "steps": [
                            {"title": "Read /workspace/tools/bridge_checklist.py", "status": "done"},
                            {"title": "Run check_interactive_investigation_gate(name, args)", "status": "in_progress"},
                            {"title": "config/runtime_rules.json", "status": "pending"},
                        ]
                    }
                },
            },
        }
        extracted = extract_update_steps_payload(ev)
        self.assertEqual(
            extracted,
            [
                {"title": "Read", "status": "done"},
                {"title": "Run", "status": "in_progress"},
                {"title": "Active step", "status": "pending"},
            ],
        )

        # Direct tracker steps (bypassing extract_update_steps_payload) are still sanitized when rendered
        tracker = ChecklistTracker(turn_start_time=1000.0)
        tracker.apply_steps(
            [
                {"title": "Inspect batch_guard.py", "status": "done"},
                {"title": "Audit tools/bridge_engine.py (sync_checklist_card())", "status": "in_progress"},
            ],
            now=1005.0,
        )
        view = build_checklist_layout_view(tracker, "Plain English Card", now=1010.0)
        rendered = "\n".join(_extract_view_texts(view))
        self.assertNotIn(".py", rendered)
        self.assertNotIn("tools/", rendered)
        self.assertNotIn("sync_checklist_card()", rendered)
        self.assertIn("Inspect batch_guard", rendered)
        self.assertIn("Audit", rendered)

    async def test_forge_channel_suppresses_checklist_in_init_and_reload(self):
        from tools.bridge_engine import TurnCoordinator
        from tools.bridge_pipeline import TurnTimer
        from tools.bridge_stream import AgyStreamParser

        reply_target = MagicMock()
        reply_target.reply = AsyncMock()
        with patch(
            "tools.bridge_engine.get_runtime_rules",
            return_value={"live_checklist_card_enabled": True, "forge_channel_id": 1562899941595160657},
        ):
            coord = TurnCoordinator(
                channel_id=1562899941595160657,
                prompt="Run build chunk",
                mode="home",
                reply_target=reply_target,
                status_msg=None,
                conv_id="conv-forge-suppressed",
            )
        self.assertFalse(coord.checklist_controller.enabled)

        # Hot-reloading rules with live_checklist_card_enabled=True must NOT re-enable in #forge
        lines = [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "tool_name": "update_steps",
                        "tool_info": {"parameters": {"steps": [{"title": "Build step", "status": "in_progress"}]}},
                    },
                }
            ).encode("utf-8") + b"\n",
            json.dumps(
                {
                    "event": "result",
                    "result": {"conversation_id": "conv-forge-suppressed", "status": "SUCCESS", "response": "Done."},
                }
            ).encode("utf-8") + b"\n",
            b"",
        ]
        line_iter = iter(lines)
        reader = AsyncMock()
        reader.readline = AsyncMock(side_effect=lambda: next(line_iter))
        proc = MagicMock(pid=None, returncode=0)
        parser = AgyStreamParser(conv_id="conv-forge-suppressed")
        timer = TurnTimer(channel_id=1562899941595160657, channel_name="forge")

        with (
            patch("tools.bridge_engine.set_channel_session_id"),
            patch("tools.bridge_engine.update_beacon"),
            patch("tools.bridge_engine.check_transcript_turn_status", return_value={"has_active_tool": False}),
            patch("tools.task_settle.get_turn_pending_tasks", return_value=[]),
        ):
            await coord.execute_stream_loop(
                proc=proc,
                stdout_reader=reader,
                stream_parser=parser,
                timer=timer,
                rules={
                    "live_checklist_card_enabled": True,
                    "forge_channel_id": 1562899941595160657,
                    "live_status_ticker_enabled": False,
                    "auto_thread_escalation_enabled": False,
                },
                worker_name="forge",
            )

        self.assertFalse(coord.checklist_controller.enabled)
        reply_target.reply.assert_not_called()

    def test_runtime_rules_explicitly_enables_live_checklist_card(self):
        rules_path = Path(worktree_root) / "config" / "runtime_rules.json"
        data = json.loads(rules_path.read_text(encoding="utf-8"))
        self.assertIn("live_checklist_card_enabled", data)
        self.assertIs(data["live_checklist_card_enabled"], True)


if __name__ == "__main__":
    unittest.main()
