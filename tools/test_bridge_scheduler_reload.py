import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools.bridge_handlers import handle_on_ready
from tools.bridge_scheduler import BridgeScheduler


def test_handle_on_ready_starts_workers_and_scheduler_first():
    async def _run():
        bot = MagicMock()
        bot.user = MagicMock(id=123456)
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(return_value=None)

        turn_queue = MagicMock()
        ext_turn_queue = MagicMock()
        start_workers_fn = MagicMock()
        start_scheduler_fn = AsyncMock()

        with (
            patch("tools.bridge_handlers.sync_credentials"),
            patch("tools.bridge_handlers.update_beacon"),
            patch("tools.bridge_handlers.has_notified_ready", True),
            patch(
                "tools.bridge_daemons.warmup_persistent_daemons",
                side_effect=RuntimeError("simulated warmup failure"),
            ),
        ):
            await handle_on_ready(
                bot=bot,
                turn_queue=turn_queue,
                ext_turn_queue=ext_turn_queue,
                start_workers_fn=start_workers_fn,
                start_scheduler_fn=start_scheduler_fn,
            )

        start_workers_fn.assert_called_once()
        start_scheduler_fn.assert_awaited_once()

    asyncio.run(_run())


def test_vulcan_runtime_hygiene_skips_agy_and_forge_workers(tmp_path: Path):
    sched = BridgeScheduler.__new__(BridgeScheduler)
    fake_proc = tmp_path / "proc"
    fake_proc.mkdir()

    # PID 200: an agy worker whose prompt mentions zero_mail_listener.py
    p200 = fake_proc / "200"
    p200.mkdir()
    (p200 / "cmdline").write_bytes(
        b"/usr/local/bin/agy\x00--output-format=stream-json\x00-p=edit zero_mail_listener.py\x00"
    )

    # PID 300: an actual duplicate listener daemon
    p300 = fake_proc / "300"
    p300.mkdir()
    (p300 / "cmdline").write_bytes(
        b"/usr/bin/python3\x00/workspace/tools/zero_mail_listener.py\x00run\x00"
    )

    killed = []

    def fake_Path(arg):
        if arg == "/proc":
            return fake_proc
        return Path(arg)

    with (
        patch("tools.bridge_scheduler.Path", side_effect=fake_Path),
        patch("tools.bridge_scheduler.os.kill", side_effect=lambda pid, sig: killed.append(pid)),
    ):
        res = sched._ensure_vulcan_runtime_hygiene(
            workspace_tools_dir=tmp_path / "ws_tools",
            app_dir=tmp_path / "app",
        )

    assert 200 not in killed
    assert 300 in killed
    assert res["killed_pids"] == [300]


async def _run_single_vulcan_loop_iteration(
    tmp_path: Path,
    *,
    is_busy: list | None = None,
    synced_files: list[str] | None = None,
):
    """Run one iteration of BridgeScheduler._loop in mocked Vulcan mode."""
    reload_fn = AsyncMock()
    sched = BridgeScheduler(
        dispatch_fn=AsyncMock(),
        bot=MagicMock(is_ready=MagicMock(return_value=True)),
        is_busy_fn=MagicMock(return_value=list(is_busy or [])),
        reload_fn=reload_fn,
    )
    sched._running = True
    sched._ensure_vulcan_runtime_hygiene = MagicMock(
        return_value={"synced_files": list(synced_files or []), "killed_pids": []}
    )
    sched.flush_outbox_queue = AsyncMock()

    async def stop_after_one_sleep(_seconds: float):
        sched._running = False

    with (
        patch("tools.bridge_scheduler.DATA_DIR", tmp_path),
        patch("tools.bridge_scheduler._is_vulcan_mode", return_value=True),
        patch("tools.bridge_scheduler._is_ivy_mode", return_value=False),
        patch("tools.bridge_state.update_gateway_heartbeat"),
        patch("tools.forge.forge_supervisor.tick_sync"),
        patch("tools.bridge_scheduler.asyncio.sleep", side_effect=stop_after_one_sleep),
    ):
        await sched._loop()

    return sched, reload_fn


def test_vulcan_loop_does_not_reload_on_synced_files_without_flag(tmp_path: Path):
    sched, reload_fn = asyncio.run(
        _run_single_vulcan_loop_iteration(
            tmp_path,
            synced_files=["/app/bridge_scheduler.py", "/app/forge.py"],
        )
    )

    sched._ensure_vulcan_runtime_hygiene.assert_called_once()
    reload_fn.assert_not_awaited()


def test_vulcan_loop_reloads_and_unlinks_flag_when_idle(tmp_path: Path):
    flag = tmp_path / "reload_vulcan.flag"
    flag.write_text("1", encoding="utf-8")

    _sched, reload_fn = asyncio.run(_run_single_vulcan_loop_iteration(tmp_path))

    assert not flag.exists()
    reload_fn.assert_awaited_once_with(
        None,
        initiator="scheduler",
        force=True,
        reason="Vulcan reload_vulcan.flag trigger",
    )


def test_vulcan_loop_defers_reload_and_keeps_flag_when_busy(tmp_path: Path):
    flag = tmp_path / "reload_vulcan.flag"
    flag.write_text("1", encoding="utf-8")

    _sched, reload_fn = asyncio.run(
        _run_single_vulcan_loop_iteration(
            tmp_path,
            is_busy=["active_build"],
        )
    )

    assert flag.exists()
    reload_fn.assert_not_awaited()
