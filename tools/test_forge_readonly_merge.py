"""Unit tests for FORGE read-only mount and dirty worktree merge-back guards."""

from __future__ import annotations

import os
import subprocess
import types
from pathlib import Path
from unittest import mock

import forge
import pytest


def _init_git_repo(repo_dir: Path, branch: str = "main") -> None:
    """Create a minimal local git repository with an initial commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "forge-test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Forge Test"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


class TestIsReadonlyFsGitError:
    @pytest.mark.parametrize(
        "err_text",
        [
            "error: unable to create file tools/foo.py: Read-only file system",
            "error: unable to unlink old 'config/settings.json': Read-only file system",
            "fatal: cannot lock ref 'refs/heads/main': Read-only file system",
            "READ-ONLY FILE SYSTEM while writing index",
            "OSError: [Errno 30] EROFS: '/workspace/file.py'",
            "fatal: failed with erofs during checkout",
            "error: unable to write file foo.txt (read-only mount)",
        ],
    )
    def test_detects_readonly_errors(self, err_text: str) -> None:
        assert forge._is_readonly_fs_git_error(err_text) is True

    @pytest.mark.parametrize(
        "err_text",
        [
            "",
            "CONFLICT (content): Merge conflict in tools/forge.py",
            "error: Your local changes to the following files would be overwritten by merge",
            "fatal: not a git repository",
        ],
    )
    def test_ignores_non_readonly_errors(self, err_text: str) -> None:
        assert forge._is_readonly_fs_git_error(err_text) is False

    def test_handles_none(self) -> None:
        assert forge._is_readonly_fs_git_error(None) is False  # type: ignore[arg-type]


class TestDetectReadonlyTargetPaths:
    def test_writable_paths_return_empty(self, tmp_path: Path) -> None:
        sub = tmp_path / "src"
        sub.mkdir()
        (sub / "app.py").write_text("print('ok')\n", encoding="utf-8")
        assert forge._detect_readonly_target_paths(tmp_path, ["src/app.py", "src/new_file.py"]) == []

    def test_allows_writable_0555_synoacl_directory(self, tmp_path: Path) -> None:
        """Synology synoacl Btrfs directories report POSIX 0o555 even when writable."""
        acl_dir = tmp_path / "synoacl_repo"
        acl_dir.mkdir()
        existing_file = acl_dir / "existing.py"
        existing_file.write_text("x = 1\n", encoding="utf-8")
        os.chmod(acl_dir, 0o555)
        try:
            with mock.patch("os.access", return_value=True):
                if os.geteuid() == 0:
                    detected = forge._detect_readonly_target_paths(
                        tmp_path,
                        ["synoacl_repo", "synoacl_repo/existing.py", "synoacl_repo/nested/missing.py"],
                    )
                    assert detected == []
                    # Ensure probe file was cleaned up
                    assert not list(acl_dir.glob(".forge_ro_probe_*"))
        finally:
            os.chmod(acl_dir, 0o755)

    def test_detects_0555_directory_when_write_probe_fails_erofs_or_eacces(self, tmp_path: Path) -> None:
        import errno

        ro_dir = tmp_path / "ro_sub"
        ro_dir.mkdir()
        existing_file = ro_dir / "existing.py"
        existing_file.write_text("x = 1\n", encoding="utf-8")
        os.chmod(ro_dir, 0o555)
        try:
            with (
                mock.patch("os.access", return_value=True),
                mock.patch("tempfile.mkstemp", side_effect=OSError(errno.EROFS, "Read-only file system")),
            ):
                detected = forge._detect_readonly_target_paths(
                    tmp_path,
                    ["ro_sub", "ro_sub/existing.py", "ro_sub/nested/missing.py"],
                )
                assert detected == ["ro_sub", "ro_sub/existing.py", "ro_sub/nested/missing.py"]
        finally:
            os.chmod(ro_dir, 0o755)

    def test_detects_non_writable_access_denial(self, tmp_path: Path) -> None:
        ro_file = tmp_path / "locked.txt"
        ro_file.write_text("locked\n", encoding="utf-8")
        with mock.patch("os.access", side_effect=lambda path, mode: str(path) != str(ro_file)):
            detected = forge._detect_readonly_target_paths(tmp_path, ["locked.txt"])
            assert detected == ["locked.txt"]

    def test_detects_mocked_statvfs_st_rdonly(self, tmp_path: Path) -> None:
        target = tmp_path / "mounted" / "file.py"
        target.parent.mkdir()
        target.write_text("pass\n", encoding="utf-8")
        st_rdonly = getattr(os, "ST_RDONLY", 1)
        fake_vfs = types.SimpleNamespace(f_flag=st_rdonly)
        with mock.patch("os.statvfs", return_value=fake_vfs):
            detected = forge._detect_readonly_target_paths(tmp_path, ["mounted/file.py", "mounted/new.py"])
            assert detected == ["mounted/file.py", "mounted/new.py"]


class TestIsNonRetryableChunkFailure:
    def test_recognizes_readonly_mount_marker(self) -> None:
        is_nr, reason = forge.is_non_retryable_chunk_failure(
            "[NON_RETRYABLE_READONLY_MOUNT] Cannot merge verified commit abc1234"
        )
        assert is_nr is True
        assert "read-only" in reason.lower()

    def test_still_recognizes_spec_error(self) -> None:
        is_nr, reason = forge.is_non_retryable_chunk_failure("[NON_RETRYABLE_SPEC_ERROR] missing script")
        assert is_nr is True
        assert reason

    def test_normal_error_is_retryable(self) -> None:
        is_nr, reason = forge.is_non_retryable_chunk_failure("AssertionError: expected 1 == 2")
        assert is_nr is False
        assert reason == ""


class TestGetDirtyTrackedPaths:
    def test_filters_untracked_and_keeps_tracked(self, tmp_path: Path) -> None:
        porcelain = (
            " M tools/forge.py\n"
            "A  tools/new_tracked.py\n"
            "R  old_name.py -> new_name.py\n"
            "?? untracked_scratch.txt\n"
            "!! ignored.log"
        )
        fake_proc = subprocess.CompletedProcess(
            args=["git", "status", "--porcelain"],
            returncode=0,
            stdout=porcelain,
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=fake_proc):
            paths = forge._get_dirty_tracked_paths(tmp_path)
        assert paths == ["tools/forge.py", "tools/new_tracked.py", "old_name.py", "new_name.py"]


class TestPrepareCleanRepoAndSyncBase:
    def test_stash_failure_logs_warning_and_does_not_crash(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        (repo_dir / "README.md").write_text("dirty change\n", encoding="utf-8")

        real_run = subprocess.run

        def fake_run(cmd: list[str], *args, **kwargs):
            if isinstance(cmd, list) and cmd[:3] == ["git", "stash", "push"]:
                assert kwargs.get("text") is True
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=1,
                    stdout="",
                    stderr="error: unable to unlink old 'README.md': Read-only file system",
                )
            return real_run(cmd, *args, **kwargs)

        with mock.patch("subprocess.run", side_effect=fake_run):
            ref = forge._prepare_clean_repo_and_sync_base(repo_dir, "main", before_merge=True)

        assert ref == "main"
        captured = capsys.readouterr()
        assert "git stash push failed" in captured.err
        assert "read-only filesystem detected" in captured.err
        assert "Read-only file system" in captured.err

    def test_stash_exception_logs_warning_and_does_not_crash(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo_dir = tmp_path / "repo_exc"
        _init_git_repo(repo_dir)
        (repo_dir / "README.md").write_text("dirty change\n", encoding="utf-8")

        real_run = subprocess.run

        def fake_run(cmd: list[str], *args, **kwargs):
            if isinstance(cmd, list) and cmd[:3] == ["git", "stash", "push"]:
                raise OSError("EROFS")
            return real_run(cmd, *args, **kwargs)

        with mock.patch("subprocess.run", side_effect=fake_run):
            ref = forge._prepare_clean_repo_and_sync_base(repo_dir, "main", before_merge=True)

        assert ref == "main"
        captured = capsys.readouterr()
        assert "git stash push raised exception" in captured.err
        assert "EROFS" in captured.err


class TestPreserveReadonlyMergeCommit:
    def test_preserves_local_branch_and_pushes_to_origin(self, tmp_path: Path) -> None:
        bare_remote = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        subprocess.run(["git", "remote", "add", "origin", str(bare_remote)], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        # Create a commit on a side branch to simulate wt_head_ref
        subprocess.run(["git", "checkout", "-b", "chunk-work"], cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "feature.py").write_text("VAL = 42\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.py"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "verified chunk"], cwd=str(repo_dir), check=True, capture_output=True)
        wt_head_ref = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        subprocess.run(["git", "checkout", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        msg = forge._preserve_readonly_merge_commit(
            repo_dir,
            "chunk-abc",
            wt_head_ref,
            "error: unable to create file feature.py: Read-only file system",
            readonly_paths=["feature.py"],
        )

        assert msg.startswith("[NON_RETRYABLE_READONLY_MOUNT]")
        assert "forge/ro-preserved-chunk-abc" in msg
        assert wt_head_ref[:7] in msg
        assert "pushed to `origin/forge/ro-preserved-chunk-abc`" in msg
        assert "feature.py" in msg

        # Verify both local branch and remote ref exist and match wt_head_ref
        local_ref = subprocess.run(
            ["git", "rev-parse", "forge/ro-preserved-chunk-abc"],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        remote_ref = subprocess.run(
            ["git", "rev-parse", "refs/heads/forge/ro-preserved-chunk-abc"],
            cwd=str(bare_remote),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert local_ref == wt_head_ref
        assert remote_ref == wt_head_ref

    def test_push_failure_does_not_mask_readonly_error(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo_bad_origin"
        _init_git_repo(repo_dir)
        subprocess.run(
            ["git", "remote", "add", "origin", str(tmp_path / "nonexistent-remote.git")],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
        )
        head_ref = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_dir),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        msg = forge._preserve_readonly_merge_commit(
            repo_dir,
            "chunk-xyz",
            head_ref,
            "fatal: Read-only file system",
        )

        assert msg.startswith("[NON_RETRYABLE_READONLY_MOUNT]")
        assert "forge/ro-preserved-chunk-xyz" in msg
        assert "best-effort push to origin failed" in msg


class TestDetectBlockingReadonlyMergePaths:
    def test_ignores_unrelated_readonly_overlay_when_commit_touches_writable_files(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo_overlay"
        _init_git_repo(repo_dir)
        ro_dir = repo_dir / "ro_overlay"
        ro_dir.mkdir()
        (ro_dir / "rule.md").write_text("base\n", encoding="utf-8")
        (repo_dir / "writable.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add files"], cwd=str(repo_dir), check=True, capture_output=True)

        # Create a feature commit touching ONLY writable.py
        subprocess.run(["git", "checkout", "-b", "chunk-writable"], cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "writable.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "writable.py"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "edit writable"], cwd=str(repo_dir), check=True, capture_output=True)
        wt_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "checkout", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        # Simulate ro_overlay mounted read-only via ST_RDONLY
        (ro_dir / "rule.md").write_text("overlay\n", encoding="utf-8")
        st_rdonly = getattr(os, "ST_RDONLY", 1)
        real_statvfs = os.statvfs

        def fake_statvfs(path_str: str):
            if "ro_overlay" in str(path_str):
                return types.SimpleNamespace(f_flag=st_rdonly)
            return real_statvfs(path_str)

        with mock.patch("os.statvfs", side_effect=fake_statvfs):
            assert forge._detect_blocking_readonly_merge_paths(repo_dir, "main", wt_head) == []

    def test_blocks_when_commit_modifies_readonly_path(self, tmp_path: Path) -> None:
        repo_dir = tmp_path / "repo_ro_target"
        _init_git_repo(repo_dir)
        ro_dir = repo_dir / "ro_overlay"
        ro_dir.mkdir()
        (ro_dir / "rule.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add rule"], cwd=str(repo_dir), check=True, capture_output=True)

        subprocess.run(["git", "checkout", "-b", "chunk-ro"], cwd=str(repo_dir), check=True, capture_output=True)
        (ro_dir / "rule.md").write_text("updated\n", encoding="utf-8")
        subprocess.run(["git", "add", "ro_overlay/rule.md"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "edit ro rule"], cwd=str(repo_dir), check=True, capture_output=True)
        wt_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
        ).stdout.strip()
        subprocess.run(["git", "checkout", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        st_rdonly = getattr(os, "ST_RDONLY", 1)
        real_statvfs = os.statvfs

        def fake_statvfs(path_str: str):
            if "ro_overlay" in str(path_str):
                return types.SimpleNamespace(f_flag=st_rdonly)
            return real_statvfs(path_str)

        with mock.patch("os.statvfs", side_effect=fake_statvfs):
            assert forge._detect_blocking_readonly_merge_paths(repo_dir, "main", wt_head) == ["ro_overlay/rule.md"]
