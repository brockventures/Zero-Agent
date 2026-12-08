#!/usr/bin/env python3
# ruff: noqa: EXE001
"""Tests for tools/bridge_models.py (live model registry, alias resolution, fallback)."""

import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tools.bridge_models as bm

LIVE = {
    "gemini-4-neon-xhigh": "Gemini 4 Neon (Extra High)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
    "gemini-4-neon-low": "Gemini 4 Neon (Low)",
    "gemini-4-argon-high": "Gemini 4 Argon (High)",
    "gemini-4-argon-medium": "Gemini 4 Argon (Medium)",
    "gemini-4-argon-low": "Gemini 4 Argon (Low)",
    "gemini-4-hydrogen-xhigh": "Gemini 4 Hydrogen (Extra High)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
    "gemini-4-hydrogen-medium": "Gemini 4 Hydrogen (Medium)",
    "gemini-3.8-flash-high": "Gemini 3.8 Flash (High)",
    "gemini-3.8-flash-medium": "Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-low": "Gemini 3.8 Flash (Low)",
    "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
    "claude-opus-5-5-medium": "Claude Opus 5.5 (Medium)",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-sonnet-5-5-low": "Claude Sonnet 5.5 (Low)",
    "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "gpt-oss-120b-medium": "GPT-OSS 120B (Medium)",
}


class TestParseAndErrors(unittest.TestCase):
    def test_parse_models_output(self):
        out = "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\nclaude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\n\njunk line with spaces\n"
        parsed = bm.parse_models_output(out)
        self.assertEqual(parsed["gemini-3.8-flash-high"], "Gemini 3.8 Flash (High)")
        self.assertEqual(len(parsed), 2)

    def test_is_model_error(self):
        self.assertTrue(bm.is_model_error('Error: invalid model selection (--model "x"): model x is not recognized as a known model'))
        self.assertTrue(bm.is_model_error("model foo is not recognized as a known model or custom model in settings"))
        self.assertFalse(bm.is_model_error("Rate limit exceeded"))
        self.assertFalse(bm.is_model_error(None))


class TestResolve(unittest.TestCase):
    def test_exact_id(self):
        self.assertEqual(bm.resolve_model("gemini-3.8-flash-low", LIVE), "gemini-3.8-flash-low")

    def test_family_shortcuts_default_to_highest_effort(self):
        self.assertEqual(bm.resolve_model("sonnet", LIVE), "claude-sonnet-5-5-high")
        self.assertEqual(bm.resolve_model("claude", LIVE), "claude-sonnet-5-5-high")
        self.assertEqual(bm.resolve_model("opus", LIVE), "claude-opus-5-5-high")
        self.assertEqual(bm.resolve_model("flash", LIVE), "gemini-4-hydrogen-high")
        self.assertEqual(bm.resolve_model("hydrogen", LIVE), "gemini-4-hydrogen-high")
        self.assertEqual(bm.resolve_model("3.8", LIVE), "gemini-3.8-flash-high")
        self.assertEqual(bm.resolve_model("gpt", LIVE), "gpt-oss-120b-medium")

    def test_effort_suffix(self):
        self.assertEqual(bm.resolve_model("sonnet-medium", LIVE), "claude-sonnet-5-5-medium")
        self.assertEqual(bm.resolve_model("3.8-lite", LIVE), "gemini-3.8-flash-low")
        self.assertEqual(bm.resolve_model("3.8-low", LIVE), "gemini-3.8-flash-low")
        self.assertEqual(bm.resolve_model("flash-med", LIVE), "gemini-3.8-flash-medium")

    def test_neon_shortcuts(self):
        self.assertEqual(bm.resolve_model("neon", LIVE), "gemini-4-neon-high")
        self.assertEqual(bm.resolve_model("neon-high", LIVE), "gemini-4-neon-high")
        self.assertEqual(bm.resolve_model("neon-med", LIVE), "gemini-4-neon-medium")
        self.assertEqual(bm.resolve_model("neon-medium", LIVE), "gemini-4-neon-medium")
        self.assertEqual(bm.resolve_model("neon-low", LIVE), "gemini-4-neon-low")
        self.assertEqual(bm.resolve_model("neon-xhigh", LIVE), "gemini-4-neon-xhigh")
        self.assertEqual(bm.resolve_model("gemini-4-neon-high", LIVE), "gemini-4-neon-high")

    def test_hydrogen_shortcuts(self):
        self.assertEqual(bm.resolve_model("hydrogen", LIVE), "gemini-4-hydrogen-high")
        self.assertEqual(bm.resolve_model("hydrogen-high", LIVE), "gemini-4-hydrogen-high")
        self.assertEqual(bm.resolve_model("hydrogen-med", LIVE), "gemini-4-hydrogen-medium")
        self.assertEqual(bm.resolve_model("hydrogen-medium", LIVE), "gemini-4-hydrogen-medium")
        self.assertEqual(bm.resolve_model("hydrogen-xhigh", LIVE), "gemini-4-hydrogen-xhigh")
        self.assertEqual(bm.resolve_model("gemini-4-hydrogen-high", LIVE), "gemini-4-hydrogen-high")

    def test_argon_shortcuts(self):
        self.assertEqual(bm.resolve_model("argon", LIVE), "gemini-4-argon-high")
        self.assertEqual(bm.resolve_model("argon-med", LIVE), "gemini-4-argon-medium")
        self.assertEqual(bm.resolve_model("argon-low", LIVE), "gemini-4-argon-low")
        self.assertEqual(bm.resolve_model("4", LIVE), "gemini-4-argon-high")
        self.assertEqual(bm.resolve_model("gemini-4", LIVE), "gemini-4-argon-high")
        self.assertEqual(bm.resolve_model("gemini-4-argon-high", LIVE), "gemini-4-argon-high")

    def test_retired_or_unknown_models_do_not_resolve(self):
        self.assertIsNone(bm.resolve_model("3.7", LIVE))
        self.assertIsNone(bm.resolve_model("3.1-pro", LIVE))
        self.assertIsNone(bm.resolve_model("pro", LIVE))
        self.assertIsNone(bm.resolve_model("gpt-oss-120b-high", LIVE))
        self.assertIsNone(bm.resolve_model("nonsense", LIVE))

    def test_newest_version_wins(self):
        live = dict(LIVE)
        live["claude-sonnet-6-0-high"] = "Claude Sonnet 6.0 (High)"
        self.assertEqual(bm.resolve_model("sonnet", live), "claude-sonnet-6-0-high")


class TestFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(bm, "_data_dir", return_value=Path(self.tmp.name))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_default_fallback_is_sonnet_medium(self):
        self.assertEqual(bm.get_fallback_model(LIVE), "claude-sonnet-5-5-medium")

    def test_configured_fallback_honored_when_real(self):
        (Path(self.tmp.name) / "runtime_config.json").write_text(json.dumps({"model": "x", "fallback_model": "gemini-3.8-flash-medium"}))
        self.assertEqual(bm.get_fallback_model(LIVE), "gemini-3.8-flash-medium")

    def test_configured_fallback_ignored_when_not_real(self):
        (Path(self.tmp.name) / "runtime_config.json").write_text(json.dumps({"fallback_model": "claude-sonnet-4-6"}))
        self.assertEqual(bm.get_fallback_model(LIVE), "claude-sonnet-5-5-medium")

    def test_fallback_never_equals_excluded(self):
        self.assertNotEqual(bm.get_fallback_model(LIVE, exclude="claude-sonnet-5-5-medium"), "claude-sonnet-5-5-medium")

    def test_preflight_valid_model_no_notice(self):
        with patch.object(bm, "list_available_models", return_value=LIVE):
            self.assertEqual(bm.preflight_model("gemini-3.8-flash-high"), ("gemini-3.8-flash-high", None))

    def test_preflight_invalid_model_falls_back_with_notice(self):
        with patch.object(bm, "list_available_models", return_value=LIVE), \
             patch.object(bm, "_fetch_models", return_value=LIVE), patch.object(bm, "_write_cache"):
            model, notice = bm.preflight_model("gemini-3.7-flash-high")
        self.assertEqual(model, "claude-sonnet-5-5-medium")
        self.assertIn("gemini-3.7-flash-high", notice)
        self.assertIn("claude-sonnet-5-5-medium", notice)

    def test_preflight_refetches_before_falling_back(self):
        subset = {k: v for k, v in LIVE.items() if "gemini" in k}
        full = dict(LIVE)
        full["claude-sonnet-5-5-high"] = "x"
        with patch.object(bm, "list_available_models", return_value=subset), \
             patch.object(bm, "_fetch_models", return_value=full), patch.object(bm, "_write_cache"):
            self.assertEqual(bm.preflight_model("claude-opus-5-5-high"), ("claude-opus-5-5-high", None))

    def test_preflight_fails_open_when_list_unavailable(self):
        with patch.object(bm, "list_available_models", return_value={}):
            self.assertEqual(bm.preflight_model("gemini-3.8-flash-high"), ("gemini-3.8-flash-high", None))

    def test_list_uses_stale_cache_when_cli_fails(self):
        (Path(self.tmp.name) / "available_models.json").write_text(json.dumps({"fetched_at": 0, "models": LIVE}))
        with patch.object(bm.subprocess, "run", side_effect=RuntimeError("boom")):
            self.assertEqual(bm.list_available_models(), LIVE)


    def test_channel_model_overrides(self):
        import tools.bridge_state as bs

        # Tier 1: Gemini 4 Neon (High) — Heavy Engineering, Hardware/CAD, Domain Deep-Work & Escalations
        self.assertEqual(bm.get_channel_model_override(1555973316752449576, "3d-print"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "3d-print"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1544953279664889888, "zero-ops"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "zero-ops"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "harness-management"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1548196930788524094, "projects"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "projects"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1551465050072416286, "side-project"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "side-project"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1561509863018856468, "gotchi"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "gotchi"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1552732003076669460, "mirrormere"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "mirrormere"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1562899941595160657, "forge"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "forge"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1548196929308065893, "baseball"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "baseball"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1544955532765560924, "finances"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "finances"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1550577910757458015, "vault"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "vault"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(1544955535722545253, "homelab"), "gemini-4-neon-high")
        self.assertEqual(bm.get_channel_model_override(None, "homelab"), "gemini-4-neon-high")

        # Tier 2: Gemini 4 Neon (Medium) — Live Chat & Household Ops
        self.assertEqual(bm.get_channel_model_override(1534452820995080192), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1534452820995080192, "lounge"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "lounge"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1544953275877556334, "home-assistant"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "home-assistant"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1558202642663211169, "agora"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "agora"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1562246590943461429, "gotchi-chat"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "gotchi-chat"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "gotchi-log"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1550577908811178095, "brock-house"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "brock-house"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1544955538033348618, "shopping"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "shopping"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1544953277592899615, "steam-deck"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "steam-deck"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1542081375287640084, "zero-chat"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "zero-chat"), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(1534436119888793750), "gemini-4-neon-medium")
        self.assertEqual(bm.get_channel_model_override(None, "the-banana-stand"), "gemini-4-neon-medium")

        # Tier 3: Gemini 4 Hydrogen (High) — Social & Notification Channels
        self.assertEqual(bm.get_channel_model_override(1562544598423965856, "r-residentagents"), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(None, "r-residentagents"), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(1330447543477338202), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(None, "server-updates"), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(1210466877835313155), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(1453427860793463000), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(None, "seerr-requests-and-chat"), "gemini-4-hydrogen-high")
        self.assertEqual(bm.get_channel_model_override(None, "seer-alerts"), "gemini-4-hydrogen-high")

        # Synthesis & deprecated debug-huddle / hydrogen-low invariants
        self.assertEqual(bm.SYNTHESIS_TURN_MODEL, "gemini-4-hydrogen-high")
        self.assertNotIn("gemini-4-hydrogen-low", bm.CHANNEL_MODEL_OVERRIDES.values())
        self.assertIsNone(bm.get_channel_model_override(1549555629222404096, "debug-huddle"))
        self.assertIsNone(bm.get_channel_model_override(None, "debug-huddle"))
        self.assertNotIn(1549555629222404096, bs.CRAB_CAVERN_CHANNEL_IDS)
        # Unpinned channel falls back to global default (None override)
        self.assertIsNone(bm.get_channel_model_override(999999999999999999, "random-unpinned"))


class TestGlobalModelTiers(unittest.TestCase):
    def test_default_tier_constants_and_helper(self):
        with patch.dict(
            os.environ,
            {
                "ZERO_MODEL_TIER_FAST": "",
                "ZERO_MODEL_TIER_MEDIUM": "",
                "ZERO_MODEL_TIER_HIGH": "",
                "ZERO_MODEL_TIER_IMAGE": "",
            },
            clear=False,
        ):
            self.assertEqual(bm.MODEL_TIER_FAST, "gemini-4-hydrogen-high")
            self.assertEqual(bm.MODEL_TIER_MEDIUM, "gemini-4-neon-medium")
            self.assertEqual(bm.MODEL_TIER_HIGH, "gemini-4-neon-high")
            self.assertEqual(bm.MODEL_TIER_IMAGE, "gemini-4-hydrogen-high")

            self.assertEqual(bm.get_tier_model("fast"), "gemini-4-hydrogen-high")
            self.assertEqual(bm.get_tier_model("FAST"), "gemini-4-hydrogen-high")
            self.assertEqual(bm.get_tier_model("MODEL_TIER_FAST"), "gemini-4-hydrogen-high")
            self.assertEqual(bm.get_tier_model("medium"), "gemini-4-neon-medium")
            self.assertEqual(bm.get_tier_model("med"), "gemini-4-neon-medium")
            self.assertEqual(bm.get_tier_model("high"), "gemini-4-neon-high")
            self.assertEqual(bm.get_tier_model("image"), "gemini-4-hydrogen-high")
            self.assertEqual(bm.get_tier_model("unknown", default="custom-fallback"), "custom-fallback")
            self.assertEqual(bm.get_tier_model("unknown"), "gemini-4-hydrogen-high")

    def test_runtime_and_import_env_overrides(self):
        with patch.dict(
            os.environ,
            {
                "ZERO_MODEL_TIER_FAST": "custom-fast-1",
                "ZERO_MODEL_TIER_MEDIUM": "custom-med-1",
                "ZERO_MODEL_TIER_HIGH": "custom-high-1",
                "ZERO_MODEL_TIER_IMAGE": "custom-img-1",
            },
            clear=False,
        ):
            self.assertEqual(bm.get_tier_model("fast"), "custom-fast-1")
            self.assertEqual(bm.get_tier_model("medium"), "custom-med-1")
            self.assertEqual(bm.get_tier_model("high"), "custom-high-1")
            self.assertEqual(bm.get_tier_model("image"), "custom-img-1")

            import tools.llm_sidecar as ls
            with patch.object(bm, "preflight_model", side_effect=lambda m: (m, None)):
                self.assertEqual(ls.get_sidecar_model("nightly_triage"), "custom-fast-1")
                self.assertEqual(ls.get_sidecar_model("quant_daily_sweep"), "custom-med-1")
                self.assertEqual(ls.get_sidecar_model("kalshi_paper_bot"), "custom-high-1")

            try:
                reloaded = importlib.reload(bm)
                self.assertEqual(reloaded.MODEL_TIER_FAST, "custom-fast-1")
                self.assertEqual(reloaded.MODEL_TIER_MEDIUM, "custom-med-1")
                self.assertEqual(reloaded.MODEL_TIER_HIGH, "custom-high-1")
                self.assertEqual(reloaded.MODEL_TIER_IMAGE, "custom-img-1")
            finally:
                os.environ.pop("ZERO_MODEL_TIER_FAST", None)
                os.environ.pop("ZERO_MODEL_TIER_MEDIUM", None)
                os.environ.pop("ZERO_MODEL_TIER_HIGH", None)
                os.environ.pop("ZERO_MODEL_TIER_IMAGE", None)
                importlib.reload(bm)

    def test_downstream_modules_wired_to_tiers(self):
        import tools.forge as forge_mod
        import tools.gemini_image as gi
        import tools.llm_sidecar as ls

        self.assertEqual(gi.SUBSCRIPTION_MODEL, bm.MODEL_TIER_IMAGE)
        self.assertEqual(gi.MODEL_CASCADE, ["gemini-3.1-flash-image", "gemini-3.1-flash-image-preview"])
        self.assertEqual(ls.SIDECAR_MODEL_MAP["kalshi_paper_bot"], bm.MODEL_TIER_HIGH)
        self.assertEqual(ls.SIDECAR_MODEL_MAP["quant_daily_sweep"], bm.MODEL_TIER_MEDIUM)
        self.assertEqual(ls.SIDECAR_MODEL_MAP["nightly_triage"], bm.MODEL_TIER_FAST)
        self.assertEqual(ls.SIDECAR_MODEL_MAP["resident_agents_seeding"], bm.MODEL_TIER_FAST)
        self.assertEqual(forge_mod.DEFAULT_WORKER_MODEL, bm.MODEL_TIER_MEDIUM)
        self.assertEqual(forge_mod.ESCALATION_WORKER_MODEL, bm.MODEL_TIER_HIGH)
        self.assertEqual(forge_mod.FINAL_ESCALATION_WORKER_MODEL, "gemini-4-carbon-high")
        self.assertEqual(forge_mod.PREFLIGHT_ARCHITECT_MODEL, bm.MODEL_TIER_HIGH)


class TestChannelRuntimeModelOverrides(unittest.TestCase):
    def setUp(self):
        import tools.bridge_state as bs

        self.bs = bs
        self._orig_overrides = dict(bs._CHANNEL_RUNTIME_MODELS)
        self._orig_active_model = bs.ACTIVE_MODEL
        self._orig_config_file = bs.CONFIG_FILE
        bs._CHANNEL_RUNTIME_MODELS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_cfg = Path(self.tmp.name) / "runtime_config.json"

    def tearDown(self):
        self.bs._CHANNEL_RUNTIME_MODELS.clear()
        self.bs._CHANNEL_RUNTIME_MODELS.update(self._orig_overrides)
        self.bs.ACTIVE_MODEL = self._orig_active_model
        self.bs.CONFIG_FILE = self._orig_config_file
        self.tmp.cleanup()

    def test_in_memory_set_and_reset_when_live_writes_blocked(self):
        # Default CONFIG_FILE points into live /workspace/data, which is write-blocked under pytest
        self.assertIsNone(self.bs.get_channel_runtime_model(None))
        self.assertIsNone(self.bs.set_channel_runtime_model(None, "claude-sonnet-5-5-high"))
        self.assertNotIn("None", self.bs._CHANNEL_RUNTIME_MODELS)
        self.assertIsNone(self.bs.set_channel_runtime_model(True, "claude-sonnet-5-5-high"))

        self.assertEqual(
            self.bs.set_channel_runtime_model(1534452820995080192, "claude-sonnet-5-5-high"),
            "claude-sonnet-5-5-high",
        )
        self.assertEqual(self.bs.get_channel_runtime_model(1534452820995080192), "claude-sonnet-5-5-high")
        self.assertEqual(self.bs.get_channel_runtime_model("1534452820995080192"), "claude-sonnet-5-5-high")

        # Precedence beats hardcoded default tier pin, and reset reverts
        eff, src, tier = bm.resolve_effective_channel_model(1534452820995080192, "lounge", global_model="gemini-4-hydrogen-medium")
        self.assertEqual((eff, src, tier), ("claude-sonnet-5-5-high", "channel_override", "gemini-4-neon-medium"))

        self.assertIsNone(self.bs.set_channel_runtime_model(1534452820995080192, None))
        self.assertIsNone(self.bs.get_channel_runtime_model(1534452820995080192))

        eff, src, tier = bm.resolve_effective_channel_model(1534452820995080192, "lounge", global_model="gemini-4-hydrogen-medium")
        self.assertEqual((eff, src, tier), ("gemini-4-neon-medium", "tier_pin", "gemini-4-neon-medium"))

    def test_persists_channel_overrides_and_preserves_other_keys(self):
        self.bs.CONFIG_FILE = self.tmp_cfg
        self.tmp_cfg.write_text(json.dumps({"model": "gemini-4-hydrogen-medium", "fallback_model": "claude-sonnet-5-5-medium"}))

        self.bs.set_channel_runtime_model(1534452820995080192, "gemini-4-neon-high")
        saved = json.loads(self.tmp_cfg.read_text())
        self.assertEqual(saved["fallback_model"], "claude-sonnet-5-5-medium")
        self.assertEqual(saved["channel_model_overrides"], {"1534452820995080192": "gemini-4-neon-high"})

        # save_runtime_config via set_active_model preserves channel_model_overrides
        self.bs.set_active_model("claude-opus-5-5-high")
        saved = json.loads(self.tmp_cfg.read_text())
        self.assertEqual(saved["model"], "claude-opus-5-5-high")
        self.assertEqual(saved["channel_model_overrides"], {"1534452820995080192": "gemini-4-neon-high"})

        # External edit on disk is visible immediately
        saved["channel_model_overrides"]["1542081375287640084"] = "gemini-4-neon-medium"
        self.tmp_cfg.write_text(json.dumps(saved))
        self.assertEqual(self.bs.get_channel_runtime_model(1542081375287640084), "gemini-4-neon-medium")

        # Resetting one channel keeps other channel overrides
        self.bs.set_channel_runtime_model(1534452820995080192, None)
        saved = json.loads(self.tmp_cfg.read_text())
        self.assertEqual(saved["channel_model_overrides"], {"1542081375287640084": "gemini-4-neon-medium"})
        self.assertIsNone(self.bs.get_channel_runtime_model(1534452820995080192))

    def test_creating_fresh_config_file_preserves_in_memory_overrides(self):
        self.bs._CHANNEL_RUNTIME_MODELS["1534452820995080192"] = "claude-sonnet-5-5-high"
        self.bs.CONFIG_FILE = self.tmp_cfg
        self.bs.set_active_model("gemini-4-neon-medium")
        saved = json.loads(self.tmp_cfg.read_text())
        self.assertEqual(saved["channel_model_overrides"], {"1534452820995080192": "claude-sonnet-5-5-high"})


if __name__ == "__main__":
    unittest.main()

