import asyncio
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import tools.bridge_commands as bc
import tools.bridge_handlers as bh
import tools.bridge_runner as br
from tools.bridge_handlers import (
    handle_on_ready,
    is_bridge_busy,
    run_channel_turn_worker,
)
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


async def _run_single_non_vulcan_loop_iteration(
    tmp_path: Path,
    *,
    in_ivy: bool = False,
    is_busy: list | None = None,
    shared_data_dir: Path | None = None,
):
    """Run one iteration of BridgeScheduler._loop in mocked Zero or Ivy mode."""
    reload_fn = AsyncMock()
    sched = BridgeScheduler(
        dispatch_fn=AsyncMock(),
        bot=MagicMock(is_ready=MagicMock(return_value=True)),
        is_busy_fn=MagicMock(return_value=list(is_busy or [])),
        reload_fn=reload_fn,
    )
    sched._running = True
    sched._evaluate_and_dispatch_jobs = AsyncMock()
    sched._sync_housekeeping = MagicMock()
    sched.flush_outbox_queue = AsyncMock()

    async def stop_after_one_sleep(_seconds: float):
        sched._running = False

    shared_dir = shared_data_dir if shared_data_dir is not None else (tmp_path / "missing_shared")
    with (
        patch("tools.bridge_scheduler.DATA_DIR", tmp_path),
        patch("tools.bridge_scheduler.BEACON_FILE", tmp_path / "liveness_beacon.json"),
        patch("tools.bridge_scheduler.BOT_STATUS_FILE", tmp_path / "bot_status.json"),
        patch("tools.bridge_commands.DATA_DIR", tmp_path),
        patch("tools.bridge_commands.SHARED_ZERO_DATA_DIR", shared_dir),
        patch("tools.bridge_scheduler._is_vulcan_mode", return_value=False),
        patch("tools.bridge_scheduler._is_ivy_mode", return_value=in_ivy),
        patch("tools.task_settle.check_and_dispatch_completed_tasks"),
        patch("tools.forge.forge_supervisor.tick_sync"),
        patch("tools.bridge_scheduler.asyncio.sleep", side_effect=stop_after_one_sleep),
    ):
        await sched._loop()

    return sched, reload_fn


def test_queue_and_ivy_readonly_shared_ledger_polling(tmp_path: Path):
    shared_dir = tmp_path / "opt_zero_data"
    ivy_dir = tmp_path / "ivy_data"
    shared_dir.mkdir()
    ivy_dir.mkdir()

    res = bc.queue_bridge_reload_request(
        agents=["zero", "vulcan", "ivy"],
        reason="Shared bridge merge",
        build_id="fg-123",
        initiator="forge",
        data_dir=shared_dir,
    )
    assert res["queued"] is True
    assert res["agents"] == ["zero", "vulcan", "ivy"]
    req_id = res["request_id"]
    assert req_id

    # Make Zero's shared directory read-only (0o555) to mirror /opt/zero/workspace/data in Ivy
    req_file = shared_dir / "bridge_reload_requests.json"
    req_file.chmod(0o444)
    shared_dir.chmod(0o555)
    try:
        pending_ivy = bc.get_pending_reload_request(
            "ivy",
            boot_time=time.time(),
            data_dir=ivy_dir,
            shared_data_dir=shared_dir,
        )
        assert pending_ivy is not None
        assert pending_ivy["request_id"] == req_id
        assert pending_ivy["build_id"] == "fg-123"
        assert pending_ivy["reason"] == "Shared bridge merge"

        # Applying records solely in Ivy's writable DATA_DIR and never touches read-only shared_dir
        bc.mark_reload_request_applied("ivy", req_id, auto=True, data_dir=ivy_dir)
        assert (ivy_dir / "bridge_reload_applied_ivy.json").exists()
        assert not (shared_dir / "bridge_reload_applied_ivy.json").exists()

        # Idempotent: same request_id is never returned again
        assert (
            bc.get_pending_reload_request(
                "ivy",
                boot_time=time.time(),
                data_dir=ivy_dir,
                shared_data_dir=shared_dir,
            )
            is None
        )
    finally:
        shared_dir.chmod(0o755)
        req_file.chmod(0o644)


def test_clear_reload_flags_preserves_shared_ledger(tmp_path: Path):
    flag = tmp_path / "reload_bridge.flag"
    flag.write_text("1", encoding="utf-8")
    res = bc.queue_bridge_reload_request(
        agents=["zero", "vulcan", "ivy"],
        reason="Preserve ledger test",
        data_dir=tmp_path,
    )
    applied = bc.mark_reload_request_applied("zero", "prior-req", auto=True, data_dir=tmp_path)
    assert applied

    with patch("tools.bridge_commands.DATA_DIR", tmp_path), patch("tools.bridge_state.DATA_DIR", tmp_path):
        bc._clear_reload_flags()

    assert not flag.exists()
    assert (tmp_path / "bridge_reload_requests.json").exists()
    assert (tmp_path / "bridge_reload_applied_zero.json").exists()
    assert bc.get_pending_reload_request("vulcan", data_dir=tmp_path)["request_id"] == res["request_id"]


def test_ledger_respects_boot_time_ttl_and_deferral_beyond_10_minutes(tmp_path: Path):
    now = time.time()
    req_file = tmp_path / "bridge_reload_requests.json"
    req_file.write_text(
        json.dumps(
            {
                "version": 1,
                "agents": {
                    "zero": {
                        "request_id": "stale-req",
                        "requested_at": now - 1200.0,
                        "reason": "Too old before boot",
                    },
                    "vulcan": {
                        "request_id": "deferred-req",
                        "requested_at": now - 900.0,
                        "reason": "Deferred behind long build",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Stale relative to current boot_time (now - 1200 < now - 600) -> skipped
    assert bc.get_pending_reload_request("zero", boot_time=now, data_dir=tmp_path) is None

    # Deferred > 10 minutes while process stayed booted since before request -> still valid
    boot_before_request = now - 1000.0
    pending_vulcan = bc.get_pending_reload_request(
        "vulcan",
        boot_time=boot_before_request,
        data_dir=tmp_path,
    )
    assert pending_vulcan is not None
    assert pending_vulcan["request_id"] == "deferred-req"


def test_circuit_breaker_blocks_3_auto_reloads_but_ignores_manual(tmp_path: Path):
    # 3 manual reloads (auto=False) must NOT trip the auto-reload circuit breaker
    for idx in range(4):
        bc.mark_reload_request_applied("zero", f"manual-{idx}", auto=False, data_dir=tmp_path)

    res = bc.queue_bridge_reload_request(
        agents=["zero"],
        reason="Should still be allowed after manual reloads",
        data_dir=tmp_path,
    )
    pending = bc.get_pending_reload_request("zero", data_dir=tmp_path)
    assert pending is not None
    assert pending["request_id"] == res["request_id"]

    # 3 auto reloads (auto=True) within 180s MUST trip the circuit breaker
    for idx in range(3):
        bc.mark_reload_request_applied("zero", f"auto-{idx}", auto=True, data_dir=tmp_path)

    res2 = bc.queue_bridge_reload_request(
        agents=["zero"],
        reason="Should be suppressed by circuit breaker",
        data_dir=tmp_path,
    )
    assert res2["queued"] is True
    assert bc.get_pending_reload_request("zero", data_dir=tmp_path) is None


def test_scheduler_loop_defers_when_busy_and_fires_idempotently_when_idle_all_roles(tmp_path: Path):
    # 1) Vulcan: defer when busy, fire once idle, then never re-fire same request_id
    res_v = bc.queue_bridge_reload_request(["vulcan"], reason="Vulcan bridge update", data_dir=tmp_path)
    with patch("tools.bridge_commands.DATA_DIR", tmp_path):
        _sched_busy, reload_busy = asyncio.run(
            _run_single_vulcan_loop_iteration(tmp_path, is_busy=["#forge:build-1"])
        )
    reload_busy.assert_not_awaited()

    with patch("tools.bridge_commands.DATA_DIR", tmp_path):
        _sched_idle, reload_idle = asyncio.run(_run_single_vulcan_loop_iteration(tmp_path, is_busy=[]))
    reload_idle.assert_awaited_once_with(
        None,
        initiator="auto-reload",
        force=True,
        reason="Vulcan bridge update",
        announce=False,
    )

    with patch("tools.bridge_commands.DATA_DIR", tmp_path):
        _sched_again, reload_again = asyncio.run(_run_single_vulcan_loop_iteration(tmp_path, is_busy=[]))
    reload_again.assert_not_awaited()
    assert bc.get_pending_reload_request("vulcan", data_dir=tmp_path) is None
    applied_v = json.loads((tmp_path / "bridge_reload_applied_vulcan.json").read_text(encoding="utf-8"))
    assert any(e["request_id"] == res_v["request_id"] for e in applied_v["entries"])

    # 2) Zero: defer when busy (e.g., voice session), fire once idle
    res_z = bc.queue_bridge_reload_request(["zero"], reason="Zero bridge update", data_dir=tmp_path)
    _z_busy, z_reload_busy = asyncio.run(
        _run_single_non_vulcan_loop_iteration(tmp_path, in_ivy=False, is_busy=["#zero-voice"])
    )
    z_reload_busy.assert_not_awaited()

    _z_idle, z_reload_idle = asyncio.run(
        _run_single_non_vulcan_loop_iteration(tmp_path, in_ivy=False, is_busy=[])
    )
    z_reload_idle.assert_awaited_once_with(
        None,
        initiator="auto-reload",
        force=True,
        reason="Zero bridge update",
        announce=False,
    )
    _z_again, z_reload_again = asyncio.run(
        _run_single_non_vulcan_loop_iteration(tmp_path, in_ivy=False, is_busy=[])
    )
    z_reload_again.assert_not_awaited()
    applied_z = json.loads((tmp_path / "bridge_reload_applied_zero.json").read_text(encoding="utf-8"))
    assert any(e["request_id"] == res_z["request_id"] for e in applied_z["entries"])

    # 3) Ivy: reads from read-only shared_data_dir and writes applied ledger to writable DATA_DIR
    shared_dir = tmp_path / "shared_zero"
    ivy_dir = tmp_path / "ivy_local"
    shared_dir.mkdir()
    ivy_dir.mkdir()
    res_i = bc.queue_bridge_reload_request(["ivy"], reason="Ivy shared bridge update", data_dir=shared_dir)
    _i_busy, i_reload_busy = asyncio.run(
        _run_single_non_vulcan_loop_iteration(
            ivy_dir, in_ivy=True, is_busy=["#baseball"], shared_data_dir=shared_dir
        )
    )
    i_reload_busy.assert_not_awaited()

    _i_idle, i_reload_idle = asyncio.run(
        _run_single_non_vulcan_loop_iteration(
            ivy_dir, in_ivy=True, is_busy=[], shared_data_dir=shared_dir
        )
    )
    i_reload_idle.assert_awaited_once_with(
        None,
        initiator="auto-reload",
        force=True,
        reason="Ivy shared bridge update",
        announce=False,
    )
    _i_again, i_reload_again = asyncio.run(
        _run_single_non_vulcan_loop_iteration(
            ivy_dir, in_ivy=True, is_busy=[], shared_data_dir=shared_dir
        )
    )
    i_reload_again.assert_not_awaited()
    applied_i = json.loads((ivy_dir / "bridge_reload_applied_ivy.json").read_text(encoding="utf-8"))
    assert any(e["request_id"] == res_i["request_id"] for e in applied_i["entries"])


def test_execute_bridge_reload_skips_git_sync_on_ivy(tmp_path: Path):
    async def _run():
        mock_bot = MagicMock()
        mock_bot.close = AsyncMock()
        mock_channel = MagicMock()
        mock_channel.send = AsyncMock()
        bc._reload_in_progress = False
        try:
            with (
                patch.dict(os.environ, {}, clear=False),
                patch("tools.bridge_commands.DATA_DIR", tmp_path),
                patch("tools.bridge_state.DATA_DIR", tmp_path),
                patch("tools.bridge_commands.IN_FLIGHT_FILE", tmp_path / "ivy_in_flight.json"),
                patch("tools.bridge_commands.is_vulcan_agent", return_value=False),
                patch("tools.bridge_commands.is_ivy_agent", return_value=True),
                patch("tools.bridge_commands.get_active_agent_role", return_value="ivy"),
                patch("tools.bridge_commands.record_restart_intent"),
                patch("tools.bridge_git_sync.sync_git_on_reload") as mock_git_sync,
                patch("tools.bridge_daemons.daemon_manager.shutdown_all", new_callable=AsyncMock),
                patch("tools.classifier.warm_classifier.shutdown"),
                patch("os.execv") as mock_execv,
            ):
                os.environ.pop("AGENT_NAME", None)
                await bc.execute_bridge_reload(
                    bot=mock_bot,
                    channel=mock_channel,
                    initiator="auto-reload",
                    reason="Ivy shared bridge reload",
                    announce=True,
                )

            mock_git_sync.assert_not_called()
            mock_channel.send.assert_awaited_once_with("🔄 Reloading Ivy bridge in-place...")
            mock_execv.assert_called_once()
        finally:
            bc._reload_in_progress = False

    asyncio.run(_run())


def test_is_bridge_busy_voice_on_zero_and_skips_forge_on_ivy():
    orig_active = br.active_proc
    orig_ext = br.ext_active_proc
    br.active_proc = None
    br.ext_active_proc = None
    try:
        fake_voice_mod = MagicMock()
        fake_voice_mod._voice_manager = MagicMock(is_active=True)

        # On Zero: active voice session marks bridge busy and prevents auto-reload
        with (
            patch.dict(sys.modules, {"tools.bridge_voice": fake_voice_mod}),
            patch("tools.bridge_handlers.get_active_agent_role", return_value="zero"),
            patch("tools.bridge_handlers.is_vulcan_agent", return_value=False),
            patch("tools.bridge_handlers.is_ivy_agent", return_value=False),
            patch("tools.forge.has_active_forge_builds", return_value=[]),
        ):
            busy = is_bridge_busy()
        assert "#zero-voice" in busy

        # On Ivy: skips has_active_forge_builds() and skips bridge_voice check
        with (
            patch.dict(sys.modules, {"tools.bridge_voice": fake_voice_mod}),
            patch("tools.bridge_handlers.get_active_agent_role", return_value="ivy"),
            patch("tools.bridge_handlers.is_vulcan_agent", return_value=False),
            patch("tools.bridge_handlers.is_ivy_agent", return_value=True),
            patch("tools.forge.has_active_forge_builds", return_value=["fg-should-be-skipped"]) as mock_forge_busy,
        ):
            ivy_busy = is_bridge_busy()
        mock_forge_busy.assert_not_called()
        assert ivy_busy == []
    finally:
        br.active_proc = orig_active
        br.ext_active_proc = orig_ext


def test_post_turn_channel_worker_honors_reload_ledger(tmp_path: Path):
    async def _run():
        res = bc.queue_bridge_reload_request(["zero"], reason="Post-turn ledger merge", data_dir=tmp_path)
        ch_q = asyncio.Queue()
        msg = MagicMock()
        msg.channel = MagicMock(id=999001)
        await ch_q.put(
            {
                "prompt": "hello",
                "status_msg": None,
                "reply_target": msg,
                "attachments": [],
                "channel_id": 999001,
            }
        )
        reload_mock = AsyncMock()
        neighbor_task = MagicMock()
        neighbor_task.done.return_value = False
        bh.channel_active_tasks[888002] = neighbor_task
        try:
            with (
                patch("tools.bridge_handlers.DATA_DIR", tmp_path),
                patch("tools.bridge_commands.DATA_DIR", tmp_path),
                patch("tools.bridge_handlers.get_active_agent_role", return_value="zero"),
                patch("tools.bridge_handlers.is_vulcan_agent", return_value=False),
                patch("tools.bridge_handlers.is_ivy_agent", return_value=False),
                patch("tools.bridge_handlers.execute_agy_turn", new_callable=AsyncMock),
                patch("tools.bridge_handlers.is_fast_lane_channel", return_value=True),
                patch("tools.forge.has_active_forge_builds", return_value=[]),
            ):
                # Neighbor channel busy -> defers reload without marking applied
                await run_channel_turn_worker(
                    999001,
                    ch_q,
                    MagicMock(),
                    reload_fn=reload_mock,
                )
                reload_mock.assert_not_awaited()
                assert bc.get_pending_reload_request("zero", data_dir=tmp_path) is not None

                # Neighbor channel finishes -> next turn triggers ledger auto-reload & marks applied
                neighbor_task.done.return_value = True
                await ch_q.put(
                    {
                        "prompt": "hello again",
                        "status_msg": None,
                        "reply_target": msg,
                        "attachments": [],
                        "channel_id": 999001,
                    }
                )
                await run_channel_turn_worker(
                    999001,
                    ch_q,
                    MagicMock(),
                    reload_fn=reload_mock,
                )
                reload_mock.assert_awaited_once_with(
                    None,
                    initiator="auto-reload",
                    force=True,
                    reason="Post-turn ledger merge",
                    announce=False,
                )
                assert bc.get_pending_reload_request("zero", data_dir=tmp_path) is None
                applied_data = json.loads((tmp_path / "bridge_reload_applied_zero.json").read_text(encoding="utf-8"))
                assert any(e["request_id"] == res["request_id"] for e in applied_data["entries"])
        finally:
            bh.channel_active_tasks.pop(888002, None)

    asyncio.run(_run())

