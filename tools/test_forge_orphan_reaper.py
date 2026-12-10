"""Unit and integration tests for FORGE /proc-based orphan process reaper."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools import forge


def _make_fake_proc_pid(
    proc_root: Path,
    pid: int,
    *,
    stat_state: str = "S",
    comm: str = "python3",
    ppid: int = 1,
    env: dict[str, str] | None = None,
    cwd_target: str | None = None,
) -> Path:
    """Populate a fake /proc/<pid> directory for deterministic unit tests."""
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "stat").write_text(
        f"{pid} ({comm}) {stat_state} {ppid} {pid} {pid} 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 100\n",
        encoding="utf-8",
    )
    if env is not None:
        raw = b"\x00".join(f"{k}={v}".encode() for k, v in env.items()) + b"\x00"
        (pdir / "environ").write_bytes(raw)
    if cwd_target is not None:
        os.symlink(cwd_target, pdir / "cwd")
    return pdir


class TestFindWorktreeOrphanPids:
    def test_matches_environ_cwd_deleted_and_excludes_protected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        fake_proc = tmp_path / "proc"
        fake_proc.mkdir()
        wt_dir = tmp_path / "forge-wt-build1-c0"
        wt_dir.mkdir()
        sibling_dir = tmp_path / "forge-wt-build1-c01"
        sibling_dir.mkdir()
        unrelated_dir = tmp_path / "other-dir"
        unrelated_dir.mkdir()

        # Non-numeric entries should be ignored cleanly
        (fake_proc / "self").mkdir()
        (fake_proc / "meminfo").write_text("MemTotal: 1024 kB\n", encoding="utf-8")

        self_pid = os.getpid()
        fake_ancestor_pid = 22222
        monkeypatch.setattr(forge, "_get_ancestor_pids", lambda: {self_pid, fake_ancestor_pid})

        # Protected PIDs that even with matching environ/cwd must NEVER be returned
        _make_fake_proc_pid(fake_proc, 1, env={"FORGE_CHUNK_WORKTREE": str(wt_dir)}, cwd_target=str(wt_dir))
        _make_fake_proc_pid(fake_proc, self_pid, env={"FORGE_CHUNK_WORKTREE": str(wt_dir)}, cwd_target=str(wt_dir))
        _make_fake_proc_pid(
            fake_proc, fake_ancestor_pid, env={"FORGE_CHUNK_WORKTREE": str(wt_dir)}, cwd_target=str(wt_dir)
        )

        # Zombie process with spaces/parens in comm must be skipped
        _make_fake_proc_pid(
            fake_proc,
            40001,
            stat_state="Z",
            comm="pytest (worker 1)",
            env={"FORGE_CHUNK_WORKTREE": str(wt_dir)},
            cwd_target=str(wt_dir),
        )

        # Match 1: FORGE_CHUNK_WORKTREE exact (with trailing slash normalization)
        _make_fake_proc_pid(
            fake_proc,
            40010,
            env={"PATH": "/usr/bin", "FORGE_CHUNK_WORKTREE": f"{wt_dir}/"},
            cwd_target=str(unrelated_dir),
        )
        # Match 2: FORGE_CHUNK_ID match even if cwd is elsewhere
        _make_fake_proc_pid(
            fake_proc,
            40011,
            env={"FORGE_CHUNK_ID": "chunk-xyz"},
            cwd_target=str(unrelated_dir),
        )
        # Match 3: cwd directly inside worktree subdirectory
        _make_fake_proc_pid(
            fake_proc,
            40012,
            env={"PATH": "/usr/bin"},
            cwd_target=str(wt_dir / "tools" / "sub"),
        )
        # Match 4: cwd pointing to deleted worktree root
        _make_fake_proc_pid(
            fake_proc,
            40013,
            env={"PATH": "/usr/bin"},
            cwd_target=f"{wt_dir} (deleted)",
        )
        # Match 5: cwd pointing to deleted worktree subdirectory
        _make_fake_proc_pid(
            fake_proc,
            40014,
            env={"PATH": "/usr/bin"},
            cwd_target=f"{wt_dir}/nested (deleted)",
        )

        # Non-match 1: sibling directory with shared prefix
        _make_fake_proc_pid(
            fake_proc,
            40020,
            env={"FORGE_CHUNK_WORKTREE": str(sibling_dir)},
            cwd_target=f"{sibling_dir} (deleted)",
        )
        # Non-match 2: unrelated directory and different chunk_id
        _make_fake_proc_pid(
            fake_proc,
            40021,
            env={"FORGE_CHUNK_ID": "chunk-other", "FORGE_CHUNK_WORKTREE": str(unrelated_dir)},
            cwd_target=str(unrelated_dir),
        )

        found_with_chunk = forge._find_worktree_orphan_pids(wt_dir, chunk_id="chunk-xyz", proc_root=fake_proc)
        assert found_with_chunk == [40010, 40011, 40012, 40013, 40014]

        # Without chunk_id, 40011 (only matched via FORGE_CHUNK_ID) is not matched
        found_no_chunk = forge._find_worktree_orphan_pids(wt_dir, proc_root=fake_proc)
        assert found_no_chunk == [40010, 40012, 40013, 40014]

    def test_matches_symlinked_worktree_via_realpath(self, tmp_path: Path):
        fake_proc = tmp_path / "proc"
        fake_proc.mkdir()
        real_wt = tmp_path / "real-wt"
        real_wt.mkdir()
        link_wt = tmp_path / "link-wt"
        os.symlink(real_wt, link_wt)

        _make_fake_proc_pid(fake_proc, 41001, env={"FORGE_CHUNK_WORKTREE": str(real_wt)})
        _make_fake_proc_pid(fake_proc, 41002, cwd_target=f"{real_wt}/sub (deleted)")

        assert forge._find_worktree_orphan_pids(link_wt, proc_root=fake_proc) == [41001, 41002]

    def test_missing_proc_root_and_root_dir_guard(self, tmp_path: Path):
        # Non-Linux fallback when /proc does not exist
        assert forge._find_worktree_orphan_pids(tmp_path / "wt", proc_root=tmp_path / "no-such-proc") == []
        # Safety guard: never scan for "/" as a worktree root
        fake_proc = tmp_path / "proc"
        fake_proc.mkdir()
        _make_fake_proc_pid(fake_proc, 42001, cwd_target="/tmp")
        assert forge._find_worktree_orphan_pids("/", proc_root=fake_proc) == []

    def test_permission_errors_ignored_gracefully(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        fake_proc = tmp_path / "proc"
        fake_proc.mkdir()
        wt_dir = tmp_path / "wt-perm"
        wt_dir.mkdir()

        # PID 43001 has no readable environ (missing), but readable cwd matching wt_dir
        _make_fake_proc_pid(fake_proc, 43001, env=None, cwd_target=str(wt_dir))

        # PID 43002 raises PermissionError on read_bytes and readlink
        p43002 = _make_fake_proc_pid(fake_proc, 43002, env={"FORGE_CHUNK_WORKTREE": str(wt_dir)})
        orig_read_bytes = Path.read_bytes

        def _guarded_read_bytes(self: Path) -> bytes:
            if self.parent == p43002 and self.name == "environ":
                raise PermissionError("EACCES")
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
        assert forge._find_worktree_orphan_pids(wt_dir, proc_root=fake_proc) == [43001]


class TestReapWorktreeOrphanProcesses:
    def test_never_signals_self_or_ancestor_pgid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        fake_proc = tmp_path / "proc"
        fake_proc.mkdir()
        wt_dir = tmp_path / "wt-pgid-guard"
        wt_dir.mkdir()

        own_pgid = os.getpgrp()
        _make_fake_proc_pid(fake_proc, 45001, cwd_target=str(wt_dir))

        killpg_calls: list[tuple[int, int]] = []
        kill_calls: list[tuple[int, int]] = []

        monkeypatch.setattr(os, "getpgid", lambda pid: own_pgid)
        monkeypatch.setattr(os, "killpg", lambda pgid, sig: killpg_calls.append((pgid, sig)))
        monkeypatch.setattr(os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))
        # Remove stat after first scan so loop exits cleanly without sleeping
        monkeypatch.setattr(time, "sleep", lambda _s: None)

        reaped = forge._reap_worktree_orphan_processes(wt_dir, grace_seconds=0.0, proc_root=fake_proc)
        assert reaped == [45001]
        assert killpg_calls == []
        assert any(pid == 45001 and sig == signal.SIGTERM for pid, sig in kill_calls)

    @pytest.mark.skipif(not Path("/proc").is_dir(), reason="Requires Linux /proc filesystem")
    def test_real_setsid_child_ignoring_sigterm_escalates_to_sigkill(self, tmp_path: Path):
        wt_dir = tmp_path / "forge-wt-real-sigkill-c0"
        wt_dir.mkdir()
        ready_file = wt_dir / "ready"

        script = (
            "import pathlib, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"pathlib.Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
            "while True:\n"
            "    time.sleep(0.2)\n"
        )
        child_env = os.environ.copy()
        child_env.pop("FORGE_CHUNK_WORKTREE", None)
        child_env.pop("FORGE_CHUNK_ID", None)
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(wt_dir),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready_file.exists(), "Child failed to arm SIGTERM ignore handler in time"
            assert proc.poll() is None

            reaped = forge._reap_worktree_orphan_processes(wt_dir, grace_seconds=0.3)
            assert proc.pid in reaped

            rc = proc.wait(timeout=3.0)
            assert rc == -signal.SIGKILL
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)

    @pytest.mark.skipif(not Path("/proc").is_dir(), reason="Requires Linux /proc filesystem")
    def test_real_setsid_grandchild_with_deleted_cwd_is_reaped(self, tmp_path: Path):
        wt_dir = tmp_path / "forge-wt-deleted-cwd-c0"
        wt_dir.mkdir()
        pid_file = tmp_path / "grandchild.pid"

        # Spawn a detached setsid() process inside wt_dir, then delete wt_dir so /proc/<pid>/cwd has ' (deleted)'
        script = (
            "import os, pathlib, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "while True:\n"
            "    time.sleep(0.2)\n"
        )
        child_env = os.environ.copy()
        child_env["FORGE_CHUNK_WORKTREE"] = str(wt_dir)
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(wt_dir),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pid_file.exists()

            # Delete worktree while process is still alive (exact incident condition)
            shutil.rmtree(wt_dir)
            assert not wt_dir.exists()

            # Verify matching still works via both environ and deleted cwd
            assert proc.pid in forge._find_worktree_orphan_pids(wt_dir)

            reaped = forge._reap_worktree_orphan_processes(wt_dir, grace_seconds=0.5)
            assert proc.pid in reaped
            rc = proc.wait(timeout=3.0)
            assert rc in (-signal.SIGTERM, -signal.SIGKILL)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)


class TestTeardownWiring:
    def test_unlock_and_remove_chunk_worktree_reaps_before_removal(self, tmp_path: Path):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        wt_dir = tmp_path / "forge-wt-order-c0"
        wt_dir.mkdir()

        events: list[str] = []

        def fake_reap(wp: Path | str, **_kwargs) -> list[int]:
            assert Path(wp) == wt_dir
            assert wt_dir.exists(), "Worktree must still exist when reaper runs before removal"
            events.append("reap")
            return [99999]

        def fake_run(cmd, **_kwargs):
            events.append(f"run:{' '.join(cmd[:3])}")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        orig_rmtree = shutil.rmtree

        def spy_rmtree(path, *args, **kwargs):
            events.append("rmtree")
            return orig_rmtree(path, *args, **kwargs)

        with (
            patch.object(forge, "_reap_worktree_orphan_processes", side_effect=fake_reap),
            patch.object(forge.subprocess, "run", side_effect=fake_run),
            patch.object(forge.shutil, "rmtree", side_effect=spy_rmtree),
        ):
            forge._unlock_and_remove_chunk_worktree(repo_dir, wt_dir)

        assert events[0] == "reap"
        assert "run:git worktree unlock" in events
        assert "run:git worktree remove" in events
        assert events.index("reap") < events.index("run:git worktree unlock")
        assert events.index("reap") < events.index("rmtree")
        assert not wt_dir.exists()

    def test_reconcile_forge_on_boot_reaps_before_rmtree(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        wt_root = tmp_path / "worktrees"
        wt_root.mkdir()
        stale_wt = wt_root / "forge-wt-stale123-c0"
        stale_wt.mkdir()
        db_path = tmp_path / "forge.db"
        forge.init_forge_db(db_path)

        events: list[str] = []

        def fake_reap(wp: Path | str, **_kwargs) -> list[int]:
            if Path(wp) == stale_wt:
                assert stale_wt.exists()
                events.append("reap")
            return []

        orig_rmtree = shutil.rmtree

        def spy_rmtree(path, *args, **kwargs):
            if Path(path) == stale_wt:
                events.append("rmtree")
            return orig_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(forge, "get_forge_worktree_root", lambda: wt_root)
        monkeypatch.setattr(forge, "_get_active_build_worker_ids", lambda _p: set())
        monkeypatch.setattr(forge, "_is_prod_forge_env", lambda _p: False)
        monkeypatch.setattr(forge, "_reap_worktree_orphan_processes", fake_reap)
        monkeypatch.setattr(forge.shutil, "rmtree", spy_rmtree)

        res = forge.reconcile_forge_on_boot(db_path=db_path)
        assert str(stale_wt) in res["cleaned_worktrees"]
        assert events == ["reap", "rmtree"]

    def test_verify_chunk_worktree_sets_env_and_reaps_in_finally(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        wt_dir = tmp_path / "verify-wt"
        wt_dir.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(wt_dir), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(wt_dir), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(wt_dir), check=True)
        (wt_dir / "a.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=str(wt_dir), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(wt_dir), check=True)
        (wt_dir / "a.txt").write_text("changed\n", encoding="utf-8")

        monkeypatch.delenv("FORGE_CHUNK_WORKTREE", raising=False)
        monkeypatch.delenv("ZERO_MODAL_VERIFY_OFFLOAD", raising=False)

        reap_calls: list[Path] = []
        monkeypatch.setattr(
            forge,
            "_reap_worktree_orphan_processes",
            lambda wt, **_kw: reap_calls.append(Path(wt)) or [],
        )

        marker = wt_dir / "seen_env.txt"
        cmd = f'{sys.executable} -c "import os, pathlib; pathlib.Path({str(marker)!r}).write_text(os.environ.get(\'FORGE_CHUNK_WORKTREE\', \'\'))"'
        passed, _stat, err = forge.verify_chunk_worktree(
            wt_dir,
            verification_cmd=cmd,
            target_files=["a.txt"],
            require_changes=True,
        )
        assert passed, f"verify_chunk_worktree failed: {err}"
        assert marker.read_text(encoding="utf-8") == os.path.normpath(os.path.abspath(str(wt_dir)))
        assert reap_calls == [wt_dir]
