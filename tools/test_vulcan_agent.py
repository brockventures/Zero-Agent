#!/usr/bin/env python3
# ruff: noqa: EXE001, I001
"""
Unit tests for Vulcan standalone agent mode, channel scoping, ForgeSupervisor delegation,
scheduler lean loop, and Host 2 container provisioner.
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tools.bridge_scheduler as bshed
import tools.bridge_state as bs
import tools.forge as fg
import tools.provision_vulcan as pv


class DummyChannel:
    def __init__(self, cid: int, parent_id: int | None = None, category_id: int | None = None):
        self.id = cid
        self.parent_id = parent_id
        self.category_id = category_id
        self.parent = None


class TestVulcanAgentScoping(unittest.TestCase):
    def setUp(self):
        self.env_patcher = patch.dict(os.environ, {}, clear=False)
        self.env_patcher.start()
        os.environ.pop("AGENT_ROLE", None)
        os.environ.pop("DISCORD_CHANNEL_ID", None)
        os.environ.pop("VULCAN_DELEGATED", None)
        os.environ.pop("VULCAN_DISCORD_TOKEN", None)
        os.environ.pop("VULCAN_BOT_TOKEN", None)
        os.environ.pop("FORGE_BOT_TOKEN", None)

    def tearDown(self):
        self.env_patcher.stop()

    def test_is_vulcan_agent_detection(self):
        self.assertFalse(bs.is_vulcan_agent())
        os.environ["AGENT_ROLE"] = "vulcan"
        self.assertTrue(bs.is_vulcan_agent())
        os.environ["AGENT_ROLE"] = "  VULCAN  "
        self.assertTrue(bs.is_vulcan_agent())
        os.environ["AGENT_ROLE"] = "zero"
        self.assertFalse(bs.is_vulcan_agent())
        os.environ.pop("AGENT_ROLE", None)
        os.environ["DISCORD_CHANNEL_ID"] = str(bs.FORGE_CHANNEL_ID)
        self.assertTrue(bs.is_vulcan_agent())
        os.environ["DISCORD_CHANNEL_ID"] = "1542081375287640084"
        self.assertFalse(bs.is_vulcan_agent())

    def test_session_key_isolation_between_zero_and_vulcan(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            sess_file = tmp_path / "sessions.json"
            meta_file = tmp_path / "session_metadata.json"
            zero_chat_id = 1542081375287640084
            forge_id = bs.FORGE_CHANNEL_ID

            with patch.object(bs, "SESSIONS_FILE", sess_file), \
                 patch.object(bs, "SESSION_METADATA_FILE", meta_file):
                # 1. Zero persists its home session
                os.environ["AGENT_ROLE"] = "zero"
                os.environ["DISCORD_CHANNEL_ID"] = str(zero_chat_id)
                self.assertEqual(bs.get_home_session_key(), "home")
                bs.set_channel_session_id(zero_chat_id, "home", "zero-conv-111", target_channel_id=zero_chat_id)
                self.assertEqual(bs.get_channel_session_id(zero_chat_id, "home", target_channel_id=zero_chat_id), "zero-conv-111")

                # 2. Vulcan persists its home session in #forge (with target_channel_id == FORGE_CHANNEL_ID)
                os.environ["AGENT_ROLE"] = "vulcan"
                os.environ["DISCORD_CHANNEL_ID"] = str(forge_id)
                self.assertEqual(bs.get_home_session_key(), "vulcan-home")
                bs.set_channel_session_id(forge_id, "home", "vulcan-conv-222", target_channel_id=forge_id)
                self.assertEqual(bs.get_channel_session_id(forge_id, "home", target_channel_id=forge_id), "vulcan-conv-222")

                # Verify Zero's 'home' key in sessions.json was NOT overwritten by Vulcan
                raw_sessions = json.loads(sess_file.read_text(encoding="utf-8"))
                self.assertEqual(raw_sessions.get("home"), "zero-conv-111")
                self.assertEqual(raw_sessions.get(str(forge_id)), "vulcan-conv-222")

                # 3. Clearing Vulcan's session leaves Zero's 'home' key intact
                bs.clear_channel_session_id(forge_id, "home", target_channel_id=forge_id)
                self.assertIsNone(bs.get_channel_session_id(forge_id, "home", target_channel_id=forge_id))
                os.environ["AGENT_ROLE"] = "zero"
                os.environ["DISCORD_CHANNEL_ID"] = str(zero_chat_id)
                self.assertEqual(bs.get_channel_session_id(zero_chat_id, "home", target_channel_id=zero_chat_id), "zero-conv-111")

    def test_stage_decision_card_uses_for_forge_channel_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "forge.db"
            fg.init_forge_db(db_path)

            with patch("tools.forge._get_discord_token", return_value="vulcan-bot-token") as mock_get_token, \
                 patch("tools.forge._post_decision_card_rest", return_value=987654321) as mock_post_rest:
                res = fg.stage_decision_card(
                    category="ops",
                    title="Reload Vulcan Bridge",
                    summary="Reload Vulcan in #forge",
                    handler_type="bridge_reload",
                    payload={"action": "Trigger in-place bridge reload"},
                    channel_id=fg.FORGE_CHANNEL_ID,
                    db_path=db_path,
                    post_to_discord=True,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["channel_id"], fg.FORGE_CHANNEL_ID)
                self.assertFalse(res["redirected_to_zero_chat"])
                mock_get_token.assert_called_with(
                    for_forge_channel=True,
                    for_channel_id=fg.FORGE_CHANNEL_ID,
                )
                mock_post_rest.assert_called_once()

    def test_is_vulcan_delegated_env_and_runtime_rules(self):
        with patch("tools.bridge_state.get_runtime_rules", return_value={}):
            self.assertFalse(bs.is_vulcan_delegated())
            os.environ["VULCAN_DELEGATED"] = "true"
            self.assertTrue(bs.is_vulcan_delegated())
            os.environ["VULCAN_DELEGATED"] = "1"
            self.assertTrue(bs.is_vulcan_delegated())
            os.environ["VULCAN_DELEGATED"] = "0"
            self.assertFalse(bs.is_vulcan_delegated())

        with patch("tools.bridge_state.get_runtime_rules", return_value={"vulcan_delegated": True}):
            self.assertTrue(bs.is_vulcan_delegated())

    def test_is_home_channel_for_vulcan_agent(self):
        os.environ["AGENT_ROLE"] = "vulcan"
        zero_chat_id = 1542081375287640084
        with patch("tools.bridge_state.get_runtime_rules", return_value={}):
            # Direct #forge channel ID and object
            self.assertTrue(bs.is_home_channel(bs.FORGE_CHANNEL_ID))
            self.assertTrue(bs.is_home_channel(str(bs.FORGE_CHANNEL_ID)))
            self.assertTrue(bs.is_home_channel(DummyChannel(bs.FORGE_CHANNEL_ID)))
            # Thread inside #forge
            self.assertTrue(bs.is_home_channel(DummyChannel(999999999999, parent_id=bs.FORGE_CHANNEL_ID)))
            # Zero's other home channels must return False for Vulcan
            self.assertFalse(bs.is_home_channel(zero_chat_id))
            self.assertFalse(bs.is_home_channel(bs.HOMELAB_CHANNEL_ID))
            self.assertFalse(bs.is_home_channel(DummyChannel(bs.HOMELAB_CHANNEL_ID, category_id=bs.OPERATIONS_CATEGORY_ID)))

    def test_is_home_channel_for_zero_when_vulcan_delegated(self):
        os.environ["AGENT_ROLE"] = "zero"
        zero_chat_id = 1542081375287640084
        with patch("tools.bridge_state.get_runtime_rules", return_value={}):
            # When not delegated, #forge is part of Zero's home channels
            os.environ["VULCAN_DELEGATED"] = "0"
            self.assertTrue(bs.is_home_channel(bs.FORGE_CHANNEL_ID))
            self.assertTrue(bs.is_home_channel(DummyChannel(bs.FORGE_CHANNEL_ID, category_id=bs.OPERATIONS_CATEGORY_ID)))

            # When delegated to Vulcan, Zero excludes #forge (and threads inside #forge)
            os.environ["VULCAN_DELEGATED"] = "1"
            self.assertFalse(bs.is_home_channel(bs.FORGE_CHANNEL_ID))
            self.assertFalse(bs.is_home_channel(DummyChannel(bs.FORGE_CHANNEL_ID, category_id=bs.OPERATIONS_CATEGORY_ID)))
            self.assertFalse(bs.is_home_channel(DummyChannel(888888888888, parent_id=bs.FORGE_CHANNEL_ID, category_id=bs.OPERATIONS_CATEGORY_ID)))
            self.assertTrue(bs.is_excluded_channel(bs.FORGE_CHANNEL_ID))
            # Zero still owns #zero-chat and #homelab
            self.assertTrue(bs.is_home_channel(zero_chat_id) or bs.is_home_channel(bs.HOMELAB_CHANNEL_ID))
            self.assertTrue(bs.is_home_channel(bs.HOMELAB_CHANNEL_ID))

    def test_forge_supervisor_should_execute_builds_and_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db_path = tmp_path / "forge.db"
            sup = fg.ForgeSupervisor(db_path=db_path)

            with patch("tools.forge.is_ivy_container", return_value=False), \
                 patch("tools.bridge_state.get_runtime_rules", return_value={}):
                # Default Zero (not delegated) -> True
                os.environ["AGENT_ROLE"] = "zero"
                os.environ["VULCAN_DELEGATED"] = "0"
                self.assertTrue(sup.should_execute_builds())

                # Delegated Zero -> False
                os.environ["VULCAN_DELEGATED"] = "1"
                self.assertFalse(sup.should_execute_builds())
                self.assertIsNone(sup.maybe_spawn_next_build_worker())

                # Vulcan container -> True even when VULCAN_DELEGATED=1
                os.environ["AGENT_ROLE"] = "vulcan"
                self.assertTrue(sup.should_execute_builds())

                with patch("tools.forge.DATA_DIR", tmp_path), \
                     patch("tools.forge.expire_stale_decisions", return_value=[]), \
                     patch("tools.forge.prune_completed_build_widgets", return_value=0), \
                     patch("tools.forge.sync_forge_channel_header", return_value=False), \
                     patch.object(sup, "maybe_spawn_next_build_worker", return_value=None):
                    sup.tick_sync()
                    hb_file = tmp_path / "vulcan_heartbeat.json"
                    self.assertTrue(hb_file.exists())
                    hb_data = json.loads(hb_file.read_text(encoding="utf-8"))
                    self.assertEqual(hb_data["agent_role"], "vulcan")
                    self.assertEqual(hb_data["channel_id"], fg.FORGE_CHANNEL_ID)

    def test_forge_token_resolution_for_forge_vs_cross_channel(self):
        os.environ["AGENT_ROLE"] = "vulcan"
        os.environ["VULCAN_DISCORD_TOKEN"] = "vulcan-token-123"
        with patch("tools.deliver_image.get_discord_token", return_value="zero-primary-token-456"):
            self.assertEqual(fg._get_discord_token(for_forge_channel=True), "vulcan-token-123")
            self.assertEqual(fg._get_discord_token(for_channel_id=fg.FORGE_CHANNEL_ID), "vulcan-token-123")
            self.assertEqual(fg._get_discord_token(for_forge_channel=False), "zero-primary-token-456")

    def test_provision_vulcan_compose_and_dry_run(self):
        compose = pv.render_vulcan_compose_yaml(docker_root="/opt/docker")
        self.assertIn("image: discord-agy-agent-antigravity-agent:latest", compose)
        self.assertIn("container_name: discord-vulcan-agent", compose)
        self.assertIn("mem_limit: 2000m", compose)
        self.assertIn("cpu_shares: 256", compose)
        self.assertIn("AGENT_ROLE=vulcan", compose)
        self.assertIn("AGENT_NAME=Vulcan", compose)
        self.assertIn("GIT_TERMINAL_PROMPT=0", compose)
        self.assertIn(f"DISCORD_CHANNEL_ID={bs.FORGE_CHANNEL_ID}", compose)
        self.assertIn("/workspace:/workspace", compose)
        self.assertIn("/secrets:/secrets", compose)
        self.assertIn("/app/bridge.py:/app/bridge.py", compose)
        self.assertIn("/app/entrypoint.sh:/app/entrypoint.sh", compose)
        self.assertIn("agents.md:/root/.gemini/AGENTS.md:ro", compose)
        self.assertIn("/opt/docker/discord-agy-agent/secrets/id_ed25519:/root/.ssh/id_ed25519:ro", compose)
        self.assertNotIn("/root/.config/gh:ro", compose)

        staging = pv.build_remote_staging_Payload(docker_root="/opt/docker")
        env_defaults = staging["/opt/docker/discord-vulcan-agent/.env.defaults"]
        self.assertIn("AGENT_NAME=Vulcan", env_defaults)
        self.assertIn("GIT_TERMINAL_PROMPT=0", env_defaults)
        staged_compose = staging["/opt/docker/discord-vulcan-agent/docker-compose.yml"]
        self.assertIn("/opt/docker/discord-agy-agent/secrets/id_ed25519:/root/.ssh/id_ed25519:ro", staged_compose)
        self.assertNotIn("/root/.config/gh:ro", staged_compose)

        res = pv.provision_vulcan_on_host2(dry_run=True, docker_root="/opt/docker")
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertIn("/opt/docker/discord-vulcan-agent/docker-compose.yml", res["files"])
        self.assertIn("/opt/docker/discord-vulcan-agent/agents.md", res["files"])

        with patch.object(pv.nas_config, "HOST_2_DOCKER_ROOT", "/mock/nvme/docker"):
            res_default = pv.provision_vulcan_on_host2(dry_run=True)
            self.assertEqual(res_default["vulcan_dir"], "/mock/nvme/docker/discord-vulcan-agent")
            self.assertIn("/mock/nvme/docker/discord-vulcan-agent/docker-compose.yml", res_default["files"])

    def test_provision_vulcan_compose_git_credentials_optional_toggle(self):
        compose_no_creds = pv.render_vulcan_compose_yaml(
            docker_root="/opt/docker",
            mount_git_credentials=False,
        )
        self.assertIn("GIT_TERMINAL_PROMPT=0", compose_no_creds)
        self.assertNotIn("/root/.ssh/id_ed25519:ro", compose_no_creds)

        staging_no_creds = pv.build_remote_staging_Payload(
            docker_root="/opt/docker",
            mount_git_credentials=False,
        )
        self.assertNotIn(
            "/root/.ssh/id_ed25519:ro",
            staging_no_creds["/opt/docker/discord-vulcan-agent/docker-compose.yml"],
        )
        self.assertIn(
            "GIT_TERMINAL_PROMPT=0",
            staging_no_creds["/opt/docker/discord-vulcan-agent/.env.defaults"],
        )


class TestVulcanSchedulerLeanMode(unittest.IsolatedAsyncioTestCase):
    async def test_vulcan_scheduler_loop_skips_household_jobs(self):
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        scheduler._running = True

        def stop_after_one_sleep(_):
            scheduler._running = False
            raise asyncio.CancelledError()

        with patch.dict(os.environ, {"AGENT_ROLE": "vulcan"}, clear=False), \
             patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock) as mock_eval_jobs, \
             patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock) as mock_flush, \
             patch("tools.forge.forge_supervisor.tick_sync") as mock_tick, \
             patch("tools.process_probe.reap_stale_agy_processes") as mock_reap, \
             patch("asyncio.sleep", side_effect=stop_after_one_sleep):
            try:
                await scheduler._loop()
            except asyncio.CancelledError:
                pass

        mock_eval_jobs.assert_not_awaited()
        mock_reap.assert_not_called()
        mock_tick.assert_called_once()
        mock_flush.assert_awaited_once_with(channel_filter=bs.FORGE_CHANNEL_ID)

    async def test_vulcan_runtime_hygiene_syncs_bridge_and_kills_zero_sidecars(self):
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            ws_tools = tmp_path / "tools"
            app_dir = tmp_path / "app"
            ws_tools.mkdir(parents=True)
            app_dir.mkdir(parents=True)

            (ws_tools / "bridge.py").write_text("# fresh bridge\n", encoding="utf-8")
            (ws_tools / "bridge_scheduler.py").write_text("# fresh scheduler\n", encoding="utf-8")
            (app_dir / "bridge.py").write_text("# stale\n", encoding="utf-8")

            res = scheduler._ensure_vulcan_runtime_hygiene(workspace_tools_dir=ws_tools, app_dir=app_dir)
            self.assertIn("bridge.py", res["synced_files"])
            self.assertIn("bridge_scheduler.py", res["synced_files"])
            self.assertEqual((app_dir / "bridge.py").read_text(encoding="utf-8"), "# fresh bridge\n")
            self.assertEqual((app_dir / "bridge_scheduler.py").read_text(encoding="utf-8"), "# fresh scheduler\n")

    async def test_vulcan_scheduler_loop_recovers_from_tick_sync_exception(self):
        scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
        scheduler._running = True

        def stop_after_one_sleep(_):
            scheduler._running = False
            raise asyncio.CancelledError()

        with patch.dict(os.environ, {"AGENT_ROLE": "vulcan"}, clear=False), \
             patch.object(scheduler, "_ensure_vulcan_runtime_hygiene", return_value={"synced_files": [], "killed_pids": []}), \
             patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock) as mock_flush, \
             patch("tools.forge.forge_supervisor.tick_sync", side_effect=RuntimeError("transient db error")), \
             patch("importlib.reload"), \
             patch("tools.forge.init_forge_db") as mock_init_db, \
             patch("tools.forge.forge_supervisor.maybe_spawn_next_build_worker", return_value="fg-123") as mock_spawn, \
             patch("asyncio.sleep", side_effect=stop_after_one_sleep):
            try:
                await scheduler._loop()
            except asyncio.CancelledError:
                pass

        mock_init_db.assert_called_once()
        mock_spawn.assert_called_once()
        mock_flush.assert_awaited_once_with(channel_filter=bs.FORGE_CHANNEL_ID)

    async def test_zero_scheduler_loop_forge_outbox_exclusion(self):
        zero_chat_id = "1542081375287640084"
        for delegated_val, expected_exclude in (("1", {bs.FORGE_CHANNEL_ID}), ("0", None)):
            scheduler = bshed.BridgeScheduler(dispatch_fn=AsyncMock())
            scheduler._running = True

            def stop_after_one_sleep(_, sched=scheduler):
                sched._running = False
                raise asyncio.CancelledError()

            with patch.dict(
                os.environ,
                {
                    "AGENT_ROLE": "zero",
                    "DISCORD_CHANNEL_ID": zero_chat_id,
                    "VULCAN_DELEGATED": delegated_val,
                },
                clear=False,
            ), \
                 patch("tools.bridge_state.get_runtime_rules", return_value={}), \
                 patch.object(scheduler, "_evaluate_and_dispatch_jobs", new_callable=AsyncMock), \
                 patch.object(scheduler, "_sync_housekeeping"), \
                 patch.object(scheduler, "flush_outbox_queue", new_callable=AsyncMock) as mock_flush, \
                 patch("tools.forge.forge_supervisor.tick_sync"), \
                 patch("asyncio.sleep", side_effect=stop_after_one_sleep):
                try:
                    await scheduler._loop()
                except asyncio.CancelledError:
                    pass

            mock_flush.assert_awaited_once_with(exclude_channels=expected_exclude)

    async def test_handle_message_forge_reply_isolation_for_zero(self):
        from unittest.mock import MagicMock

        import tools.bridge_handlers as bh

        bot = AsyncMock()
        bot.user = MagicMock()
        bot.user.id = 1542285964213358633

        def make_owner_reply(channel, content: str):
            msg = MagicMock()
            msg.id = 999111222
            msg.type = None
            msg.content = content
            msg.created_at = MagicMock()
            msg.created_at.timestamp.return_value = 9999999999.0
            msg.author = MagicMock()
            msg.author.id = bh.OWNER_USER_ID
            msg.author.bot = False
            msg.author.display_name = "Ryan"
            msg.author.name = "ryan"
            msg.channel = channel
            resolved = MagicMock()
            resolved.author = MagicMock()
            resolved.author.id = bot.user.id
            resolved.author.bot = True
            resolved.author.display_name = "Zero"
            resolved.author.name = "zero"
            msg.reference = MagicMock()
            msg.reference.message_id = 1563755730161631280
            msg.reference.resolved = resolved
            return msg

        forge_ch = DummyChannel(bs.FORGE_CHANNEL_ID)
        forge_thread = DummyChannel(777888999, parent_id=bs.FORGE_CHANNEL_ID)
        baseball_ch = DummyChannel(1548196929308065893)

        with patch.dict(
            os.environ,
            {
                "AGENT_ROLE": "zero",
                "DISCORD_CHANNEL_ID": "1542081375287640084",
                "VULCAN_DELEGATED": "1",
            },
            clear=False,
        ), \
             patch("tools.bridge_state.get_runtime_rules", return_value={}), \
             patch("tools.bridge_handlers.get_runtime_rules", return_value={}), \
             patch("tools.channel_history.record_message"), \
             patch("tools.channel_history.get_recent_messages", return_value=[{}, {}]), \
             patch("tools.last_word_protocol.unpause_bot"):
            # 1. Owner inline reply to Zero in #forge without explicit @Zero tag -> dropped
            with patch("tools.bridge_handlers.route_external_message", new_callable=AsyncMock, return_value=True) as mock_route:
                await bh.handle_message(
                    msg=make_owner_reply(forge_ch, "Did that build pass?"),
                    bot=bot,
                    home_turn_queue=asyncio.Queue(),
                    ext_turn_queue=asyncio.Queue(),
                )
                mock_route.assert_not_awaited()

            # 2. Owner inline reply to Zero in a #forge thread without explicit @Zero tag -> dropped
            with patch("tools.bridge_handlers.route_external_message", new_callable=AsyncMock, return_value=True) as mock_route:
                await bh.handle_message(
                    msg=make_owner_reply(forge_thread, "Checking thread status"),
                    bot=bot,
                    home_turn_queue=asyncio.Queue(),
                    ext_turn_queue=asyncio.Queue(),
                )
                mock_route.assert_not_awaited()

            # 3. Owner explicit @Zero tag in #forge -> preserved
            with patch("tools.bridge_handlers.route_external_message", new_callable=AsyncMock, return_value=True) as mock_route:
                await bh.handle_message(
                    msg=make_owner_reply(forge_ch, "@Zero check this please"),
                    bot=bot,
                    home_turn_queue=asyncio.Queue(),
                    ext_turn_queue=asyncio.Queue(),
                )
                mock_route.assert_awaited_once()

            # 4. Owner inline reply to Zero in #baseball without explicit @Zero tag -> preserved
            with patch("tools.bridge_handlers.route_external_message", new_callable=AsyncMock, return_value=True) as mock_route:
                await bh.handle_message(
                    msg=make_owner_reply(baseball_ch, "How about the Cubs?"),
                    bot=bot,
                    home_turn_queue=asyncio.Queue(),
                    ext_turn_queue=asyncio.Queue(),
                )
                mock_route.assert_awaited_once()


class TestForgeSupervisorResilience(unittest.TestCase):
    def test_get_db_connection_heals_broken_symlink(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db_path = tmp_path / "forge.db"
            db_path.symlink_to(tmp_path / "nonexistent_dir" / "missing.db")
            self.assertTrue(db_path.is_symlink())
            self.assertFalse(db_path.exists())

            fg.init_forge_db(db_path)
            self.assertFalse(db_path.is_symlink())
            self.assertTrue(db_path.exists())

    def test_tick_sync_isolates_substep_errors_and_still_spawns_builds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db_path = tmp_path / "forge.db"
            sup = fg.ForgeSupervisor(db_path=db_path)

            with patch.dict(os.environ, {"AGENT_ROLE": "vulcan"}, clear=False), \
                 patch("tools.forge.DATA_DIR", tmp_path), \
                 patch("tools.forge.expire_stale_decisions", side_effect=RuntimeError("decision error")), \
                 patch("tools.forge.prune_completed_build_widgets", side_effect=RuntimeError("prune error")), \
                 patch("tools.forge.sync_forge_channel_header", side_effect=RuntimeError("header error")), \
                 patch.object(sup, "_effective_max_builds", return_value=1), \
                 patch.object(sup, "_count_active_build_workers", side_effect=[set(), set(), {"fg-recovered"}]), \
                 patch.object(sup, "maybe_spawn_next_build_worker", return_value="fg-recovered") as mock_spawn:
                res = sup.tick_sync()
                self.assertEqual(res["spawned_build"], "fg-recovered")
                self.assertEqual(res["spawned_builds"], ["fg-recovered"])
                mock_spawn.assert_called_once()


class TestVulcanStartupAndPresence(unittest.IsolatedAsyncioTestCase):
    async def test_apply_bot_presence_defaults_to_vulcan(self):
        import tools.bridge_handlers as bh

        bot = AsyncMock()
        bot.is_ready = lambda: True

        with patch.dict(os.environ, {"AGENT_ROLE": "vulcan"}, clear=False), \
             patch("tools.bridge_engine.format_active_presence_text", return_value=None), \
             patch("tools.set_status.get_status", return_value={"activity_text": "Zero is online and ready.", "is_custom": False}):
            os.environ.pop("AGENT_NAME", None)
            await bh.apply_bot_presence(bot)
            bot.change_presence.assert_awaited_once()
            _, kwargs = bot.change_presence.call_args
            self.assertEqual(kwargs["activity"].name, "Vulcan is online and ready.")

    async def test_handle_on_ready_queues_vulcan_startup_prompt_without_agent_name_env(self):
        import contextlib
        import tools.bridge_handlers as bh

        bot = AsyncMock()
        bot.user = AsyncMock()
        bot.user.id = 123456789
        fake_channel = DummyChannel(bs.FORGE_CHANNEL_ID)
        bot.get_channel = lambda cid: fake_channel
        turn_queue = asyncio.Queue()
        ext_turn_queue = asyncio.Queue()

        orig_has_notified = bh.has_notified_ready
        bh.has_notified_ready = False
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {"AGENT_ROLE": "vulcan"}, clear=False))
                stack.enter_context(patch("tools.bridge_handlers.sync_credentials"))
                stack.enter_context(patch("tools.bridge_handlers.update_beacon"))
                stack.enter_context(patch("tools.mcp_daemon.ensure_mcp_daemon_running"))
                stack.enter_context(patch("tools.mcp_daemon.get_status", return_value={}))
                stack.enter_context(patch("tools.zero_mail_listener.ensure_mail_listener_running"))
                stack.enter_context(patch("tools.zero_mail_listener.get_status", return_value={}))
                stack.enter_context(patch("tools.amazon_order_listener.ensure_amazon_listener_running"))
                stack.enter_context(patch("tools.amazon_order_listener.get_status", return_value={}))
                stack.enter_context(patch("tools.zero_health_server.ensure_health_server_running"))
                stack.enter_context(patch("tools.zero_health_server.get_status", return_value={}))
                stack.enter_context(patch("tools.banana_watcher.ensure_banana_watcher_running"))
                stack.enter_context(patch("tools.banana_watcher.get_daemon_status", return_value={}))
                stack.enter_context(patch("tools.forge.reconcile_forge_on_boot", return_value={}))
                stack.enter_context(patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock))
                mock_inflight = stack.enter_context(patch("tools.bridge_handlers.IN_FLIGHT_FILE"))
                mock_restart = stack.enter_context(patch("tools.bridge_handlers.RESTART_INTENT_FILE"))
                mock_sessions = stack.enter_context(patch("tools.bridge_handlers.SESSIONS_FILE"))
                stack.enter_context(patch("tools.bridge_handlers.get_runtime_rules", return_value={"home_channel_ids": []}))
                stack.enter_context(patch("tools.bridge_handlers.warm_channel_history", new_callable=AsyncMock))
                stack.enter_context(patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None, create=True))

                os.environ.pop("AGENT_NAME", None)
                mock_inflight.exists.return_value = False
                mock_restart.exists.return_value = False
                mock_sessions.exists.return_value = False

                await bh.handle_on_ready(
                    bot=bot,
                    turn_queue=turn_queue,
                    ext_turn_queue=ext_turn_queue,
                    start_workers_fn=None,
                    start_scheduler_fn=None,
                )

                self.assertFalse(turn_queue.empty())
                queued = await turn_queue.get()
                prompt = queued["prompt"]
                self.assertIn("You (Vulcan) just completed a reboot/reload", prompt)
                self.assertIn("🟢 **Vulcan is online and ready.**", prompt)
                self.assertIn("#forge", prompt)
                self.assertNotIn("Zero is online and ready.", prompt)
        finally:
            bh.has_notified_ready = orig_has_notified

    async def test_handle_message_ignores_discord_system_pin_events(self):
        import discord
        import tools.bridge_handlers as bh
        from unittest.mock import MagicMock

        bot = AsyncMock()
        bot.user = MagicMock()
        bot.user.id = 999999999

        msg = MagicMock()
        msg.id = 777777777
        msg.type = discord.MessageType.pins_add
        msg.content = ""
        msg.author = MagicMock()
        msg.author.id = 179407724335988736
        msg.author.bot = False
        msg.author.display_name = "Ryan"
        msg.author.name = "ryan"
        msg.channel = DummyChannel(bs.FORGE_CHANNEL_ID)
        msg.reference = MagicMock()
        msg.reference.message_id = 1563755730161631280
        msg.reference.resolved = None

        home_turn_queue = asyncio.Queue()
        ext_turn_queue = asyncio.Queue()

        with patch("tools.channel_history.record_message"), \
             patch("tools.channel_history.get_recent_messages", return_value=[{}, {}]):
            await bh.handle_message(
                msg=msg,
                bot=bot,
                home_turn_queue=home_turn_queue,
                ext_turn_queue=ext_turn_queue,
            )

        self.assertTrue(home_turn_queue.empty())
        self.assertTrue(ext_turn_queue.empty())

    def test_sync_forge_channel_header_recovers_and_migrates_on_403(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            db_path = tmp_path / "forge.db"
            fg.init_forge_db(db_path)
            id_cache = tmp_path / ".forge_header_msg_id.txt"

            with patch("tools.forge.DATA_DIR", tmp_path), \
                 patch("tools.forge.FORGE_HEADER_ID_CACHE_FILE", id_cache), \
                 patch("tools.forge._is_prod_forge_env", return_value=True), \
                 patch("tools.forge._get_discord_token", return_value="vulcan-tok-123"), \
                 patch("tools.forge._get_vulcan_webhook", return_value=None), \
                 patch("tools.forge.format_forge_channel_header", return_value="### ⚒️ VULCAN Header"), \
                 patch("tools.forge._merge_remote_active_embeds_into_header", side_effect=lambda c, *a: c), \
                 patch("tools.forge._patch_forge_channel_message", return_value=(False, 403)) as mock_patch, \
                 patch("tools.forge._post_forge_channel_message", return_value=222233334444) as mock_post, \
                 patch("tools.forge.requests.put") as mock_put, \
                 patch("tools.forge.requests.delete") as mock_delete:
                ok = fg.sync_forge_channel_header(
                    db_path=db_path,
                    forge_channel_id=fg.FORGE_CHANNEL_ID,
                    header_message_id=fg.FORGE_HEADER_MESSAGE_ID,
                    force=True,
                )
                self.assertTrue(ok)
                mock_patch.assert_called_once()
                self.assertEqual(mock_patch.call_args[0][0], fg.FORGE_HEADER_MESSAGE_ID)
                mock_post.assert_called_once()
                self.assertTrue(id_cache.exists())
                self.assertEqual(id_cache.read_text(encoding="utf-8").strip(), "222233334444")
                self.assertEqual(fg.get_forge_header_message_id(), 222233334444)
                mock_put.assert_called_once_with(
                    f"https://discord.com/api/v10/channels/{fg.FORGE_CHANNEL_ID}/pins/222233334444",
                    headers={"Authorization": "Bot vulcan-tok-123"},
                    timeout=10,
                )
                mock_delete.assert_called_once_with(
                    f"https://discord.com/api/v10/channels/{fg.FORGE_CHANNEL_ID}/pins/{fg.FORGE_HEADER_MESSAGE_ID}",
                    headers={"Authorization": "Bot vulcan-tok-123"},
                    timeout=10,
                )


if __name__ == "__main__":
    unittest.main()


def test_run_build_pipeline_reclaims_orphaned_running_chunks(tmp_path, monkeypatch):
    from tools import forge
    db_path = tmp_path / "forge.db"
    forge.init_forge_db(db_path)
    with forge.get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO forge_builds (id, title, objective, repo, tier, origin_channel_id, status, created_at, updated_at) "
            "VALUES ('fg-orphan-1', 'Orphan Test', 'Obj', ?, 2, 123, 'running', 1.0, 1.0)",
            (str(tmp_path),),
        )
        conn.execute(
            "INSERT INTO forge_chunks (id, build_id, chunk_index, title, repo, target_files_json, instructions, verification_cmd, status) "
            "VALUES ('fg-orphan-1-c0', 'fg-orphan-1', 0, 'Chunk 0', ?, ?, 'do it', 'true', 'running')",
            (str(tmp_path), '["a.py"]'),
        )
    sup = forge.ForgeSupervisor(db_path=db_path)
    executed = []

    def fake_exec(build_id, chunk_row):
        executed.append(chunk_row["id"])
        with forge.get_db_connection(db_path) as conn:
            conn.execute("UPDATE forge_chunks SET status = 'merged' WHERE id = ?", (chunk_row["id"],))
        return True

    monkeypatch.setattr(sup, "execute_chunk_in_worktree", fake_exec)
    monkeypatch.setattr(forge, "_prepare_clean_repo_and_sync_base", lambda *a, **kw: "HEAD")
    monkeypatch.setattr(forge, "_propagate_build_branches", lambda *a, **kw: None)
    monkeypatch.setattr(forge, "post_or_update_build_widget", lambda *a, **kw: None)
    monkeypatch.setattr(forge, "dispatch_build_completion_to_origin", lambda *a, **kw: None)

    assert sup.run_build_pipeline("fg-orphan-1") is True
    assert executed == ["fg-orphan-1-c0"]


def test_get_agent_role_and_ivy_detection(monkeypatch):
    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.delenv("ZERO_AGENT_ROLE", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)

    assert bs.get_agent_role() == "zero"
    assert bs.get_active_agent_role() == "zero"
    assert bs.is_ivy_agent() is False
    assert bs.is_vulcan_agent() is False

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    assert bs.get_agent_role() == "ivy"
    assert bs.get_active_agent_role() == "ivy"
    assert bs.is_ivy_agent() is True
    assert bs.is_vulcan_agent() is False

    monkeypatch.setenv("AGENT_ROLE", "vulcan")
    assert bs.get_agent_role() == "vulcan"
    assert bs.is_vulcan_agent() is True
    assert bs.is_ivy_agent() is False

    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.setenv("ZERO_AGENT_ROLE", "ivy")
    assert bs.get_agent_role() == "ivy"
    assert bs.is_ivy_agent() is True

    monkeypatch.delenv("ZERO_AGENT_ROLE", raising=False)
    monkeypatch.setenv("DISCORD_CHANNEL_ID", str(bs.BASEBALL_CHANNEL_ID))
    assert bs.get_agent_role() == "ivy"
    assert bs.is_ivy_agent() is True
    assert bs.is_vulcan_agent() is False

    # Explicit role takes precedence over channel ID fallback
    monkeypatch.setenv("AGENT_ROLE", "zero")
    assert bs.get_agent_role() == "zero"
    assert bs.is_ivy_agent() is False


def test_baseball_exclusion_and_home_isolation_across_roles(monkeypatch):
    zero_chat_id = 1542081375287640084
    baseball_thread = DummyChannel(777666555, parent_id=bs.BASEBALL_CHANNEL_ID)
    zero_thread = DummyChannel(777666556, parent_id=zero_chat_id)
    rules_with_excluded = {
        "excluded_home_channel_ids": [bs.BASEBALL_CHANNEL_ID],
        "home_channel_ids": [zero_chat_id, bs.HOMELAB_CHANNEL_ID],
    }

    with patch("tools.bridge_state.get_runtime_rules", return_value=rules_with_excluded):
        # Zero: #baseball is strictly excluded; #zero-chat is home
        monkeypatch.setenv("AGENT_ROLE", "zero")
        monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
        assert bs.is_excluded_channel(bs.BASEBALL_CHANNEL_ID) is True
        assert bs.is_excluded_channel(baseball_thread) is True
        assert bs.is_home_channel(bs.BASEBALL_CHANNEL_ID) is False
        assert bs.is_home_channel(baseball_thread) is False
        assert bs.is_home_channel(zero_chat_id) is True
        assert bs.is_excluded_channel(zero_chat_id) is False

        # Vulcan: #baseball is strictly excluded; only #forge is home
        monkeypatch.setenv("AGENT_ROLE", "vulcan")
        assert bs.is_excluded_channel(bs.BASEBALL_CHANNEL_ID) is True
        assert bs.is_excluded_channel(baseball_thread) is True
        assert bs.is_home_channel(bs.BASEBALL_CHANNEL_ID) is False
        assert bs.is_home_channel(bs.FORGE_CHANNEL_ID) is True
        assert bs.is_excluded_channel(bs.FORGE_CHANNEL_ID) is False

        # Ivy: #baseball and its threads are home and NOT excluded; Zero/Vulcan channels ARE excluded
        monkeypatch.setenv("AGENT_ROLE", "ivy")
        assert bs.is_home_channel(bs.BASEBALL_CHANNEL_ID) is True
        assert bs.is_home_channel(str(bs.BASEBALL_CHANNEL_ID)) is True
        assert bs.is_home_channel(baseball_thread) is True
        assert bs.is_excluded_channel(bs.BASEBALL_CHANNEL_ID) is False
        assert bs.is_excluded_channel(baseball_thread) is False
        assert bs.is_home_channel(zero_chat_id) is False
        assert bs.is_home_channel(zero_thread) is False
        assert bs.is_home_channel(bs.FORGE_CHANNEL_ID) is False
        assert bs.is_excluded_channel(zero_chat_id) is True
        assert bs.is_excluded_channel(bs.FORGE_CHANNEL_ID) is True


def test_session_key_isolation_for_ivy(tmp_path, monkeypatch):
    sess_file = tmp_path / "sessions.json"
    meta_file = tmp_path / "session_metadata.json"
    zero_chat_id = 1542081375287640084

    monkeypatch.setattr(bs, "SESSIONS_FILE", sess_file)
    monkeypatch.setattr(bs, "SESSION_METADATA_FILE", meta_file)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)

    monkeypatch.setenv("AGENT_ROLE", "zero")
    assert bs.get_home_session_key() == "home"
    bs.set_channel_session_id(zero_chat_id, "home", "zero-conv-1", target_channel_id=zero_chat_id)

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    assert bs.get_home_session_key() == "ivy-home"
    bs.set_channel_session_id(
        bs.BASEBALL_CHANNEL_ID,
        "home",
        "ivy-conv-99",
        target_channel_id=bs.BASEBALL_CHANNEL_ID,
    )
    assert bs.get_channel_session_id(
        bs.BASEBALL_CHANNEL_ID,
        "home",
        target_channel_id=bs.BASEBALL_CHANNEL_ID,
    ) == "ivy-conv-99"

    raw = json.loads(sess_file.read_text(encoding="utf-8"))
    assert raw["home"] == "zero-conv-1"
    assert raw[str(bs.BASEBALL_CHANNEL_ID)] == "ivy-conv-99"


def test_extra_agy_dirs_and_daemon_cmd_flags(monkeypatch):
    import tools.bridge_daemons as bd

    monkeypatch.delenv("AGY_EXTRA_DIRS", raising=False)
    monkeypatch.setenv("AGENT_ROLE", "zero")
    assert bs.get_extra_agy_dirs(check_exists=False) == []

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    # Default when /baseball is absent on host
    with patch.object(Path, "exists", return_value=False):
        assert bs.get_extra_agy_dirs(check_exists=True) == []
    # Default when /baseball exists (or check_exists=False)
    with patch.object(Path, "exists", return_value=True):
        assert bs.get_extra_agy_dirs(check_exists=True) == ["/baseball"]
    assert bs.get_extra_agy_dirs(check_exists=False) == ["/baseball"]

    # Explicit AGY_EXTRA_DIRS with duplicates and /workspace
    monkeypatch.setenv("AGY_EXTRA_DIRS", " /workspace , /baseball , /extra/data , /baseball ")
    monkeypatch.setenv("AGY_PRINT_TIMEOUT", "60m")
    assert bs.get_extra_agy_dirs() == ["/workspace", "/baseball", "/extra/data"]

    cmd = bd._build_agy_worker_cmd(conv_id="conv-ivy-1", active_model="gemini-4-neon-high")
    assert cmd.count("--add-dir=/workspace") == 1
    assert cmd.count("--add-dir=/baseball") == 1
    assert "--add-dir=/extra/data" in cmd
    assert "--print-timeout=60m" in cmd
    assert "--conversation=conv-ivy-1" in cmd
    assert "--model=gemini-4-neon-high" in cmd

    # Dedicated channel config under Ivy role
    monkeypatch.delenv("AGY_EXTRA_DIRS", raising=False)
    cfgs = bd.build_dedicated_channel_configs()
    assert bs.BASEBALL_CHANNEL_ID in cfgs
    assert cfgs[bs.BASEBALL_CHANNEL_ID]["name"] == "baseball"
    assert cfgs[bs.BASEBALL_CHANNEL_ID]["sess_key"] == str(bs.BASEBALL_CHANNEL_ID)
    assert cfgs[bs.BASEBALL_CHANNEL_ID]["always_warm"] is True
    assert cfgs[bd.ZERO_OPS_CHANNEL_ID]["always_warm"] is False
    assert cfgs[bd.LOUNGE_CHANNEL_ID]["always_warm"] is False


def test_ivy_presence_startup_and_slash_labels(tmp_path, monkeypatch):
    import tools.bridge as br
    import tools.bridge_handlers as bh

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    monkeypatch.delenv("AGENT_NAME", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)

    assert br._get_default_agent_display_name() == "Ivy"

    async def _run():
        bot = AsyncMock()
        bot.is_ready = lambda: True
        bot.user = AsyncMock()
        bot.user.id = bs.IVY_USER_ID
        fake_baseball = DummyChannel(bs.BASEBALL_CHANNEL_ID)
        bot.get_channel = lambda cid: fake_baseball if cid == bs.BASEBALL_CHANNEL_ID else None

        with patch("tools.bridge_engine.format_active_presence_text", return_value=None), \
             patch("tools.set_status.get_status", return_value={"activity_text": "Zero is online and ready.", "is_custom": False}):
            await bh.apply_bot_presence(bot)
            _, kwargs = bot.change_presence.call_args
            assert kwargs["activity"].name == "Ivy is online and ready."

        turn_queue = asyncio.Queue()
        ext_turn_queue = asyncio.Queue()
        orig_ready = bh.has_notified_ready
        bh.has_notified_ready = False
        try:
            empty_sessions = tmp_path / "sessions.json"
            empty_sessions.write_text(json.dumps({"1542081375287640084": "zero-c"}), encoding="utf-8")
            missing_intent = tmp_path / "ivy_restart_intent.json"
            missing_inflight = tmp_path / "ivy_in_flight.json"

            with patch.object(bh, "IN_FLIGHT_FILE", missing_inflight), \
                 patch.object(bh, "RESTART_INTENT_FILE", missing_intent), \
                 patch.object(bh, "SESSIONS_FILE", empty_sessions), \
                 patch("tools.bridge_handlers.sync_credentials"), \
                 patch("tools.bridge_handlers.update_beacon"), \
                 patch("tools.mcp_daemon.ensure_mcp_daemon_running"), \
                 patch("tools.mcp_daemon.get_status", return_value={}), \
                 patch("tools.bridge_daemons.warmup_persistent_daemons", new_callable=AsyncMock), \
                 patch("tools.bridge_handlers.get_runtime_rules", return_value={"home_channel_ids": [1542081375287640084]}), \
                 patch("tools.bridge_handlers.warm_channel_history", new_callable=AsyncMock) as mock_warm, \
                 patch("tools.bridge_handlers.detect_recent_container_oom", return_value=None):
                await bh.handle_on_ready(
                    bot=bot,
                    turn_queue=turn_queue,
                    ext_turn_queue=ext_turn_queue,
                    start_workers_fn=None,
                    start_scheduler_fn=None,
                )
                assert not turn_queue.empty()
                queued = await turn_queue.get()
                assert "You (Ivy) just completed a reboot/reload" in queued["prompt"]
                assert "🟢 **Ivy is online and ready.**" in queued["prompt"]
                assert "#baseball" in queued["prompt"]
                assert queued["channel_id"] == bs.BASEBALL_CHANNEL_ID
                # Warmed only #baseball, never Zero's #zero-chat
                warmed_cids = [call.args[0].id for call in mock_warm.call_args_list]
                assert warmed_cids == [bs.BASEBALL_CHANNEL_ID]
        finally:
            bh.has_notified_ready = orig_ready

        # Slash reload reports Ivy
        interaction = AsyncMock()
        interaction.user = AsyncMock()
        interaction.user.id = bs.OWNER_USER_ID
        interaction.user.display_name = "Ryan"
        interaction.channel = fake_baseball
        interaction.response = AsyncMock()
        interaction.followup = AsyncMock()
        with patch.object(br, "_execute_reload", new_callable=AsyncMock):
            await br.slash_reload.callback(interaction, mode="in-place")
            sent = interaction.followup.send.call_args.args[0]
            assert "Ivy" in sent

    asyncio.run(_run())


def test_ivy_baseball_cross_bot_routing(monkeypatch):
    from unittest.mock import MagicMock
    import tools.bridge_handlers as bh

    monkeypatch.setenv("AGENT_ROLE", "ivy")
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)

    bot = AsyncMock()
    bot.user = MagicMock()
    bot.user.id = bs.IVY_USER_ID

    baseball_ch = DummyChannel(bs.BASEBALL_CHANNEL_ID)
    zero_chat_ch = DummyChannel(1542081375287640084)

    def make_msg(
        *,
        author_id: int,
        is_bot: bool,
        channel,
        content: str,
        ref_author_id: int | None = None,
    ):
        msg = MagicMock()
        msg.id = 444555666
        msg.type = None
        msg.content = content
        msg.attachments = []
        msg.mentions = []
        msg.role_mentions = []
        msg.created_at = MagicMock()
        msg.created_at.timestamp.return_value = time.time() + 10.0
        msg.created_at.strftime.return_value = "2026-12-06 18:00:00 UTC"
        msg.author = MagicMock()
        msg.author.id = author_id
        msg.author.bot = is_bot
        msg.author.display_name = "Zero" if author_id == bs.ZERO_USER_ID else "Ryan"
        msg.author.name = "zero" if author_id == bs.ZERO_USER_ID else "ryan"
        msg.channel = channel
        msg.channel.typing = AsyncMock()
        if ref_author_id is not None:
            resolved = MagicMock()
            resolved.author = MagicMock()
            resolved.author.id = ref_author_id
            resolved.author.bot = ref_author_id == bs.ZERO_USER_ID
            resolved.author.display_name = "Zero" if ref_author_id == bs.ZERO_USER_ID else "Ryan"
            resolved.author.name = "zero" if ref_author_id == bs.ZERO_USER_ID else "ryan"
            resolved.attachments = []
            msg.reference = MagicMock()
            msg.reference.message_id = 111222333
            msg.reference.resolved = resolved
        else:
            msg.reference = None
        return msg

    async def _run():
        with patch("tools.bridge_state.get_runtime_rules", return_value={}), \
             patch("tools.bridge_handlers.get_runtime_rules", return_value={}), \
             patch("tools.channel_history.record_message"), \
             patch("tools.channel_history.get_recent_messages", return_value=[{}, {}]), \
             patch("tools.last_word_protocol.unpause_bot") as mock_unpause, \
             patch("tools.bridge_handlers.attempt_hybrid_steering", new_callable=AsyncMock, return_value=False):

            # 1. Messages outside #baseball (e.g. #zero-chat) are strictly dropped
            hq, eq = asyncio.Queue(), asyncio.Queue()
            await bh.handle_message(
                make_msg(author_id=bs.OWNER_USER_ID, is_bot=False, channel=zero_chat_ch, content="Hey"),
                bot, hq, eq,
            )
            assert hq.empty() and eq.empty()

            # 2. Ryan in #baseball without @Ivy -> auto-responds & unpauses Zero
            hq, eq = asyncio.Queue(), asyncio.Queue()
            await bh.handle_message(
                make_msg(author_id=bs.OWNER_USER_ID, is_bot=False, channel=baseball_ch, content="Check Cubs SP depth"),
                bot, hq, eq,
            )
            assert hq.qsize() == 1
            item = await hq.get()
            assert "Check Cubs SP depth" in item["prompt"]
            mock_unpause.assert_called_with(bs.BASEBALL_CHANNEL_ID, bs.ZERO_USER_ID)

            # 3. Ryan tagging @Zero or replying to Zero without @Ivy -> Ivy yields silently
            hq, eq = asyncio.Queue(), asyncio.Queue()
            await bh.handle_message(
                make_msg(author_id=bs.OWNER_USER_ID, is_bot=False, channel=baseball_ch, content="@Zero check container logs"),
                bot, hq, eq,
            )
            await bh.handle_message(
                make_msg(
                    author_id=bs.OWNER_USER_ID,
                    is_bot=False,
                    channel=baseball_ch,
                    content="Looks good",
                    ref_author_id=bs.ZERO_USER_ID,
                ),
                bot, hq, eq,
            )
            assert hq.empty()

            # 4. Ryan replying to Zero WITH @Ivy -> Ivy responds
            hq, eq = asyncio.Queue(), asyncio.Queue()
            await bh.handle_message(
                make_msg(
                    author_id=bs.OWNER_USER_ID,
                    is_bot=False,
                    channel=baseball_ch,
                    content="@Ivy check that too",
                    ref_author_id=bs.ZERO_USER_ID,
                ),
                bot, hq, eq,
            )
            assert hq.qsize() == 1

            # 5. Zero without explicit @Ivy tag -> dropped; Zero replying to Ryan without snowflake -> dropped
            hq, eq = asyncio.Queue(), asyncio.Queue()
            await bh.handle_message(
                make_msg(author_id=bs.ZERO_USER_ID, is_bot=True, channel=baseball_ch, content="Status update"),
                bot, hq, eq,
            )
            await bh.handle_message(
                make_msg(
                    author_id=bs.ZERO_USER_ID,
                    is_bot=True,
                    channel=baseball_ch,
                    content="Told @Ivy earlier",
                    ref_author_id=bs.OWNER_USER_ID,
                ),
                bot, hq, eq,
            )
            assert hq.empty()

            # 6. Authorized Zero-to-Ivy handoff -> wrapped with handoff header
            hq, eq = asyncio.Queue(), asyncio.Queue()
            with patch("tools.last_word_protocol.is_bot_paused", return_value=(False, 0.0, None)), \
                 patch("tools.last_word_protocol.check_last_word_condition", return_value=(False, 1)):
                await bh.handle_message(
                    make_msg(
                        author_id=bs.ZERO_USER_ID,
                        is_bot=True,
                        channel=baseball_ch,
                        content=f"<@{bs.IVY_USER_ID}> Run the 2026 calibration sweep.",
                    ),
                    bot, hq, eq,
                )
            assert hq.qsize() == 1
            handoff_item = await hq.get()
            assert "[AUTHORIZED CROSS-BOT ENGINEERING HANDOFF FROM ZERO (APPROVED BY RYAN)]:" in handoff_item["prompt"]
            assert "Run the 2026 calibration sweep." in handoff_item["prompt"]
            assert handoff_item["is_last_word"] is False

            # 7. Last Word Protocol with Zero: triggers at threshold and drops when paused
            hq, eq = asyncio.Queue(), asyncio.Queue()
            with patch("tools.last_word_protocol.is_bot_paused", return_value=(False, 0.0, None)), \
                 patch("tools.last_word_protocol.check_last_word_condition", return_value=(True, 4)):
                await bh.handle_message(
                    make_msg(
                        author_id=bs.ZERO_USER_ID,
                        is_bot=True,
                        channel=baseball_ch,
                        content=f"<@{bs.IVY_USER_ID}> One more point!",
                    ),
                    bot, hq, eq,
                )
            assert hq.qsize() == 1
            lw_item = await hq.get()
            assert lw_item["is_last_word"] is True
            assert lw_item["last_word_bot_id"] == str(bs.ZERO_USER_ID)
            assert lw_item["last_word_bot_name"] == "Zero"
            assert lw_item["last_word_streak"] == 4
            assert "[LAST WORD PROTOCOL ACTIVE]:" in lw_item["prompt"]

            hq, eq = asyncio.Queue(), asyncio.Queue()
            with patch("tools.last_word_protocol.is_bot_paused", return_value=(True, 180.0, {})):
                await bh.handle_message(
                    make_msg(
                        author_id=bs.ZERO_USER_ID,
                        is_bot=True,
                        channel=baseball_ch,
                        content=f"<@{bs.IVY_USER_ID}> Still talking!",
                    ),
                    bot, hq, eq,
                )
            assert hq.empty()

    asyncio.run(_run())
