import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
while "/workspace" in sys.path and REPO_ROOT != "/workspace":
    sys.path.remove("/workspace")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
elif sys.path[0] != REPO_ROOT:
    sys.path.remove(REPO_ROOT)
    sys.path.insert(0, REPO_ROOT)


class TestBridgeSlashModel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tools.bridge_state as bs

        self.bs = bs
        self._orig_overrides = dict(bs._CHANNEL_RUNTIME_MODELS)
        self._orig_active_model = bs.ACTIVE_MODEL
        bs._CHANNEL_RUNTIME_MODELS.clear()

    def tearDown(self):
        self.bs._CHANNEL_RUNTIME_MODELS.clear()
        self.bs._CHANNEL_RUNTIME_MODELS.update(self._orig_overrides)
        self.bs.ACTIVE_MODEL = self._orig_active_model

    def _make_interaction(self, channel_id=None, channel_name=None, owner_id=None):
        interaction = MagicMock()
        if owner_id is not None:
            interaction.user = MagicMock()
            interaction.user.id = owner_id
        if channel_id is not None:
            interaction.channel_id = channel_id
        if channel_name is not None:
            interaction.channel = MagicMock()
            interaction.channel.name = channel_name
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.response.send_message = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_slash_model_defers_immediately_and_uses_followup(self):
        """Verify /model calls interaction.response.defer() before slow CLI/worker operations
        and replies via interaction.followup.send() to prevent 10062 Unknown Interaction errors.
        """
        from tools import bridge

        interaction = self._make_interaction(owner_id=bridge.OWNER_USER_ID)

        fake_available = {
            "gemini-4-argon-low": "Gemini 4 Argon (Low)",
            "gemini-4-argon-high": "Gemini 4 Argon (High)",
        }

        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge._set_active_model") as mock_set,
            patch("tools.bridge_daemons.daemon_manager.recycle_all", new_callable=AsyncMock) as mock_recycle,
        ):
            await bridge.slash_model.callback(interaction, model_name="gemini-4-argon-low")

        interaction.response.defer.assert_awaited_once()
        interaction.response.send_message.assert_not_awaited()
        mock_set.assert_called_once_with("gemini-4-argon-low")
        mock_recycle.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        sent_text = interaction.followup.send.call_args[0][0]
        assert "gemini-4-argon-low" in sent_text

    async def test_slash_model_empty_arg_lists_models_via_followup(self):
        """Verify /model with no arguments also defers and sends model list via followup."""
        from tools import bridge

        interaction = self._make_interaction(owner_id=bridge.OWNER_USER_ID)

        fake_available = {
            "gemini-4-argon-low": "Gemini 4 Argon (Low)",
            "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
        }

        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge._get_active_model", return_value="gemini-4-argon-low"),
        ):
            await bridge.slash_model.callback(interaction, model_name="")

        interaction.response.defer.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        sent_text = interaction.followup.send.call_args[0][0]
        assert "Current Active Model:" in sent_text
        assert "gemini-4-argon-low" in sent_text

    async def test_slash_model_autocomplete_is_non_blocking(self):
        """Verify autocomplete reads cached models synchronously and never blocks on _fetch_models."""
        from tools import bridge

        interaction = MagicMock()
        fake_cache = {
            "fetched_at": 9999999999.0,
            "models": {
                "gemini-4-argon-low": "Gemini 4 Argon (Low)",
                "gemini-4-argon-high": "Gemini 4 Argon (High)",
            },
        }

        with (
            patch("tools.bridge_models._read_cache", return_value=fake_cache),
            patch("tools.bridge_models._fetch_models") as mock_fetch,
        ):
            argon_choices = await bridge.slash_model_autocomplete(interaction, "argon")
            neon_choices = await bridge.slash_model_autocomplete(interaction, "neon")
            reset_choices = await bridge.slash_model_autocomplete(interaction, "res")

        mock_fetch.assert_not_called()
        argon_values = [c.value for c in argon_choices]
        assert "gemini-4-argon-low" in argon_values
        assert "gemini-4-argon-high" in argon_values
        assert "neon" in [c.value for c in neon_choices]
        assert "reset" in [c.value for c in reset_choices]

    async def test_slash_model_channel_override_and_reset(self):
        """Verify /model sets per-channel runtime override, /model reports it, and /model reset clears it."""
        from tools import bridge

        interaction = self._make_interaction(
            channel_id=1534452820995080192,
            channel_name="lounge",
            owner_id=bridge.OWNER_USER_ID,
        )

        fake_available = {
            "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
            "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
        }

        # Initially /model reports #lounge's tier pin (gemini-4-neon-medium)
        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge._get_active_model", return_value="gemini-4-hydrogen-medium"),
        ):
            await bridge.slash_model.callback(interaction, model_name="")
        initial_msg = interaction.followup.send.call_args[0][0]
        assert "gemini-4-neon-medium" in initial_msg
        assert "default channel tier pin" in initial_msg

        # Switch #lounge to sonnet
        interaction.followup.send.reset_mock()
        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge._set_active_model") as mock_set,
            patch("tools.bridge_daemons.daemon_manager.recycle_all", new_callable=AsyncMock) as mock_recycle,
        ):
            await bridge.slash_model.callback(interaction, model_name="sonnet")
        mock_set.assert_called_once_with("claude-sonnet-5-5-high")
        mock_recycle.assert_awaited_once()
        assert self.bs.get_channel_runtime_model(1534452820995080192) == "claude-sonnet-5-5-high"

        # /model now reports live channel override
        interaction.followup.send.reset_mock()
        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge._get_active_model", return_value="claude-sonnet-5-5-high"),
        ):
            await bridge.slash_model.callback(interaction, model_name="")
        override_msg = interaction.followup.send.call_args[0][0]
        assert "claude-sonnet-5-5-high" in override_msg
        assert "live channel override" in override_msg

        # /model reset clears override even if list_available_models returns {}
        interaction.followup.send.reset_mock()
        with (
            patch("tools.bridge_models.list_available_models", return_value={}),
            patch("tools.bridge._get_active_model", return_value="claude-sonnet-5-5-high"),
            patch("tools.bridge_daemons.daemon_manager.recycle_all", new_callable=AsyncMock) as mock_recycle,
        ):
            await bridge.slash_model.callback(interaction, model_name="reset")
        mock_recycle.assert_awaited_once()
        assert self.bs.get_channel_runtime_model(1534452820995080192) is None
        reset_msg = interaction.followup.send.call_args[0][0]
        assert "gemini-4-neon-medium" in reset_msg

    async def test_text_model_command_sets_and_resets_channel_override(self):
        """Verify text /model and /model default in bridge_commands.py manage per-channel overrides."""
        import tools.bridge_commands as bc

        msg = MagicMock()
        msg.channel = MagicMock()
        msg.channel.id = 1534452820995080192
        msg.channel.name = "lounge"
        msg.reply = AsyncMock()
        bot = MagicMock()
        queue = asyncio.Queue()

        fake_available = {
            "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
            "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
        }

        setter = MagicMock()
        with (
            patch("tools.bridge_models.list_available_models", return_value=fake_available),
            patch("tools.bridge_daemons.daemon_manager.recycle_all", new_callable=AsyncMock) as mock_recycle,
        ):
            handled = await bc.handle_operator_command(
                msg=msg,
                bot=bot,
                content="/model sonnet",
                author_name="Tester",
                home_turn_queue=queue,
                active_model_getter=lambda: "gemini-4-hydrogen-medium",
                active_model_setter=setter,
            )
        assert handled is True
        setter.assert_called_once_with("claude-sonnet-5-5-high")
        mock_recycle.assert_awaited_once()
        assert self.bs.get_channel_runtime_model(1534452820995080192) == "claude-sonnet-5-5-high"

        # /model default clears even if CLI model fetch fails
        msg.reply.reset_mock()
        with (
            patch("tools.bridge_models.list_available_models", return_value={}),
            patch("tools.bridge_daemons.daemon_manager.recycle_all", new_callable=AsyncMock) as mock_recycle,
        ):
            handled = await bc.handle_operator_command(
                msg=msg,
                bot=bot,
                content="/model default",
                author_name="Tester",
                home_turn_queue=queue,
                active_model_getter=lambda: "claude-sonnet-5-5-high",
                active_model_setter=setter,
            )
        assert handled is True
        mock_recycle.assert_awaited_once()
        assert self.bs.get_channel_runtime_model(1534452820995080192) is None
        assert "gemini-4-neon-medium" in msg.reply.call_args[0][0]

    async def test_daemon_and_runner_precedence_channel_override_beats_tier_pin(self):
        """Verify live channel override beats CHANNEL_MODEL_OVERRIDES in PersistentChannelWorker & execute_agy_turn."""
        import tools.bridge_daemons as bd
        import tools.bridge_runner as br

        # 1. PersistentChannelWorker._start_inner precedence
        worker = bd.PersistentChannelWorker(
            channel_id=1534452820995080192,
            name="lounge",
            mode="external",
            sess_key="1534452820995080192",
        )
        self.bs.set_channel_runtime_model(1534452820995080192, "claude-sonnet-5-5-high")

        spawned_models: list[str] = []

        def fake_build_cmd(conv_id=None, active_model=None):
            spawned_models.append(active_model)
            return ["echo", "ok"]

        def make_fake_proc():
            proc = MagicMock()
            proc.pid = 4242
            proc.returncode = None
            proc.stdout = MagicMock()
            proc.stdout.readline = AsyncMock(return_value=json.dumps({"event": "init", "conversation_id": "conv-1"}).encode())
            proc.stderr = MagicMock()
            proc.stderr.readline = AsyncMock(return_value=b"")
            proc.kill = MagicMock()
            return proc

        with (
            patch.object(bd, "_build_agy_worker_cmd", side_effect=fake_build_cmd),
            patch("asyncio.create_subprocess_exec", side_effect=lambda *a, **kw: make_fake_proc()),
            patch.object(bd, "set_channel_session_id"),
            patch.object(bd, "record_daemon_pids"),
        ):
            await worker._start_inner()
            assert spawned_models[-1] == "claude-sonnet-5-5-high"

            # Clear override -> falls back to #lounge's tier pin (gemini-4-neon-medium)
            worker.is_ready = False
            worker.proc = None
            self.bs.set_channel_runtime_model(1534452820995080192, None)
            await worker._start_inner()
            assert spawned_models[-1] == "gemini-4-neon-medium"

        # 2. execute_agy_turn one-shot precedence
        self.bs.set_channel_runtime_model(1534452820995080192, "claude-sonnet-5-5-high")
        captured_cmds: list[list[str]] = []

        async def fake_exec(*cmd, **kwargs):
            captured_cmds.append(list(cmd))
            proc = MagicMock()
            proc.pid = 9001
            proc.returncode = 0
            proc.wait = AsyncMock(return_value=0)
            proc.send_signal = MagicMock()
            return proc

        reply_target = MagicMock()
        reply_target.channel = MagicMock()
        reply_target.channel.name = "lounge"
        reply_target.content = "hello"
        reply_target.reference = None

        with (
            patch.object(bd.daemon_manager, "is_dedicated_channel", return_value=False),
            patch.object(br, "sync_credentials"),
            patch.object(br, "get_channel_session_id", return_value=None),
            patch.object(br, "increment_session_turn", return_value=1),
            patch.object(br, "check_compaction_needed", return_value=(False, "")),
            patch.object(br, "prepare_turn_prompt", return_value="hello"),
            patch.object(br, "get_runtime_rules", return_value={}),
            patch.object(br, "register_active_presence", return_value="active"),
            patch.object(br, "purge_channel_steers"),
            patch.object(br, "clear_channel_turn_phase"),
            patch.object(br, "set_channel_turn_phase"),
            patch.object(br, "deliver_turn_output", new_callable=AsyncMock),
            patch.object(br, "kill_process_tree"),
            patch("pty.openpty", return_value=(101, 102)),
            patch("os.close"),
            patch("select.select", return_value=([], [], [])),
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec),
        ):
            await br.execute_agy_turn(
                prompt="hello",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                mode="external",
                channel_id=1534452820995080192,
            )
            assert "--model=claude-sonnet-5-5-high" in captured_cmds[-1]

            # Explicit per-turn model_override still takes precedence over channel runtime override
            await br.execute_agy_turn(
                prompt="hello",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                mode="external",
                channel_id=1534452820995080192,
                model_override="claude-opus-5-5-high",
            )
            assert "--model=claude-opus-5-5-high" in captured_cmds[-1]

            # Clearing channel runtime override falls back to #lounge tier pin
            self.bs.set_channel_runtime_model(1534452820995080192, None)
            await br.execute_agy_turn(
                prompt="hello",
                status_msg=None,
                reply_target=reply_target,
                attachments=[],
                mode="external",
                channel_id=1534452820995080192,
            )
            assert "--model=gemini-4-neon-medium" in captured_cmds[-1]
