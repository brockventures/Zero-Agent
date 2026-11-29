"""Unit tests for FORGE read-only mount and dirty worktree merge-back guards."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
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

        res = forge._preserve_readonly_merge_commit(
            repo_dir,
            "chunk-abc",
            wt_head_ref,
            "error: unable to create file feature.py: Read-only file system",
            readonly_paths=["feature.py"],
        )

        assert res["pushed"] is True
        assert res["error_msg"] == ""
        assert res["branch"] == "forge/ro-preserved-chunk-abc"
        assert res["commit_sha"] == wt_head_ref
        assert res["short_sha"] == wt_head_ref[: len(res["short_sha"])]
        assert res["local_branch_created"] is True
        assert res["readonly_paths"] == ["feature.py"]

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

    def test_push_fallback_when_local_branch_creation_fails(self, tmp_path: Path) -> None:
        bare_remote = tmp_path / "origin.git"
        subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

        repo_dir = tmp_path / "repo_ro_refs"
        _init_git_repo(repo_dir)
        subprocess.run(["git", "remote", "add", "origin", str(bare_remote)], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        subprocess.run(["git", "checkout", "-b", "chunk-work"], cwd=str(repo_dir), check=True, capture_output=True)
        (repo_dir / "feature.py").write_text("VAL = 99\n", encoding="utf-8")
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

        real_run = subprocess.run

        def fake_run(cmd: list[str], *args, **kwargs):
            if isinstance(cmd, list) and cmd[:3] == ["git", "branch", "-f"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=128,
                    stdout="",
                    stderr="fatal: cannot lock ref 'refs/heads/forge/ro-preserved-chunk-rorefs': Read-only file system",
                )
            return real_run(cmd, *args, **kwargs)

        with mock.patch("subprocess.run", side_effect=fake_run):
            res = forge._preserve_readonly_merge_commit(
                repo_dir,
                "chunk-rorefs",
                wt_head_ref,
                "fatal: Read-only file system",
                readonly_paths=["feature.py"],
            )

        assert res["pushed"] is True
        assert res["local_branch_created"] is False
        assert res["error_msg"] == ""
        remote_ref = subprocess.run(
            ["git", "rev-parse", "refs/heads/forge/ro-preserved-chunk-rorefs"],
            cwd=str(bare_remote),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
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

        res = forge._preserve_readonly_merge_commit(
            repo_dir,
            "chunk-xyz",
            head_ref,
            "fatal: Read-only file system",
        )

        assert res["pushed"] is False
        msg = res["error_msg"]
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


def _insert_handoff_test_build(
    db_path: Path,
    build_id: str = "fg-12345-ro-handoff",
    repo_path: str = "/workspace",
    preserved_branch: str = "forge/ro-preserved-fg-12345-ro-handoff-c0",
    preserved_sha: str = "deadbeef1234567890",
    default_branch: str = "main",
    touches_core_bridge: int = 0,
) -> None:
    """Seed a minimal build and chunk in a temp SQLite DB for handoff/landing tests."""
    forge.init_forge_db(db_path)
    now = time.time()
    plan_meta = {
        "title": "Read-Only Handoff Build",
        "repo": repo_path,
        "ro_preserved_branch": preserved_branch,
        "ro_preserved_sha": preserved_sha,
        "ro_readonly_paths": [".agents/rules/foo.md"],
        "default_branch": default_branch,
        "ro_preserved_repo": repo_path,
    }
    with forge.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 2, ?, ?, ?, ?, 'completed', ?, ?)
            """,
            (
                build_id,
                "Read-Only Handoff Build",
                "Ensure preserved branch hands off cleanly",
                repo_path,
                touches_core_bridge,
                1542081375287640084,
                1542081375287999999,
                json.dumps(plan_meta),
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, repo, instructions, verification_cmd,
                status, branch_name, diff_stat, completed_at
            ) VALUES (?, ?, 0, ?, ?, 'Edit rule', 'pytest tools/test_forge_readonly_merge.py', 'merged', ?, '1 file changed', ?)
            """,
            (
                f"{build_id}-c0",
                build_id,
                "Handoff chunk",
                repo_path,
                preserved_branch,
                now,
            ),
        )


class TestReadonlyHandoffEnvelopeAndDispatch:
    def test_format_origin_handoff_envelope_contains_required_fields(self, tmp_path: Path) -> None:
        db_p = tmp_path / "forge.db"
        _insert_handoff_test_build(db_p, touches_core_bridge=1)

        envelope = forge.format_origin_handoff_envelope("fg-12345-ro-handoff", db_path=db_p)

        assert "[FORGE BUILD HANDOFF — `fg-12345-ro-handoff`]" in envelope
        assert "Read-Only Handoff Build" in envelope
        assert "`/workspace`" in envelope
        assert "`main`" in envelope
        assert "`forge/ro-preserved-fg-12345-ro-handoff-c0`" in envelope
        assert "`deadbeef1234567890`" in envelope
        assert "`.agents/rules/foo.md`" in envelope
        assert "python3 /workspace/tools/forge.py land fg-12345-ro-handoff" in envelope
        assert "AFTER landing" in envelope

    def test_dispatch_build_handoff_queues_outbox_without_autodeploy_or_failure(self, tmp_path: Path) -> None:
        db_p = tmp_path / "forge.db"
        _insert_handoff_test_build(db_p, touches_core_bridge=1)

        with (
            mock.patch("tools.outbox.queue_outbox_message") as mock_outbox,
            mock.patch.object(forge, "_maybe_trigger_post_merge_autodeploy") as mock_autodeploy,
            mock.patch.object(forge, "stage_decision") as mock_decision,
        ):
            ok = forge.dispatch_build_handoff_to_origin("fg-12345-ro-handoff", db_path=db_p)

        assert ok is True
        mock_outbox.assert_called_once()
        kw = mock_outbox.call_args.kwargs
        assert kw["channel"] == 1542081375287999999
        assert kw["source_turn"] == "forge-handoff-fg-12345-ro-handoff"
        assert kw["msg_type"] == "agent_turn"
        assert kw["force"] is True
        assert "[FORGE BUILD HANDOFF — `fg-12345-ro-handoff`]" in kw["content"]
        assert "[FORGE BUILD FAILURE ENVELOPE" not in kw["content"]
        mock_autodeploy.assert_not_called()
        mock_decision.assert_not_called()

    def test_dispatch_build_completion_delegates_to_handoff_for_ro_preserved_build(self, tmp_path: Path) -> None:
        db_p = tmp_path / "forge.db"
        _insert_handoff_test_build(db_p, touches_core_bridge=1)

        with (
            mock.patch("tools.outbox.queue_outbox_message") as mock_outbox,
            mock.patch.object(forge, "_maybe_trigger_post_merge_autodeploy") as mock_autodeploy,
            mock.patch.object(forge, "stage_decision") as mock_decision,
        ):
            ok = forge.dispatch_build_completion_to_origin("fg-12345-ro-handoff", db_path=db_p)

        assert ok is True
        mock_outbox.assert_called_once()
        assert mock_outbox.call_args.kwargs["source_turn"] == "forge-handoff-fg-12345-ro-handoff"
        mock_autodeploy.assert_not_called()
        mock_decision.assert_not_called()


class TestSupervisorReadonlyHandoffFlow:
    def _setup_supervisor_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        with_origin: bool = True,
    ):
        db_p = tmp_path / "forge.db"
        forge.init_forge_db(db_p)
        monkeypatch.setattr(forge, "FORGE_DB_PATH", db_p)
        monkeypatch.setattr(forge, "FORGE_LOGS_DIR", tmp_path / "logs")
        monkeypatch.setattr(forge, "post_or_update_build_widget", lambda *a, **kw: None)
        monkeypatch.setattr(forge, "sync_forge_channel_header", lambda *a, **kw: None)

        repo_dir = tmp_path / "repo"
        _init_git_repo(repo_dir)
        (repo_dir / "feature.py").write_text("VAL = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "feature.py"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add feature"], cwd=str(repo_dir), check=True, capture_output=True)

        bare_remote = tmp_path / "origin.git"
        if with_origin:
            subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(bare_remote)], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo_dir), check=True, capture_output=True)

        plan = {
            "title": "RO Handoff Supervisor Test",
            "repo": str(repo_dir),
            "origin_channel_id": 1542081375287640084,
            "context_fact_sheet": ["Test read-only handoff."],
            "chunks": [
                {
                    "title": "Update feature.py",
                    "target_files": ["feature.py"],
                    "instructions": "Update VAL in feature.py",
                    "verification_cmd": "python3 -c 'import feature'",
                }
            ],
        }
        res = forge.enqueue_build(plan, db_path=db_p, post_widget=False)
        build_id = res["build_id"]

        class FakePopen:
            def __init__(self, cmd, cwd=None, **kwargs):
                Path(cwd, "feature.py").write_text("VAL = 2\n", encoding="utf-8")
                self.stdout = iter([])

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        real_popen = subprocess.Popen

        def side_effect_popen(cmd, *args, **kwargs):
            if isinstance(cmd, list) and any("/usr/local/bin/agy" in str(x) for x in cmd):
                return FakePopen(cmd, *args, **kwargs)
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", side_effect_popen)
        monkeypatch.setattr(forge, "_detect_blocking_readonly_merge_paths", lambda *a, **kw: ["feature.py"])
        return db_p, repo_dir, bare_remote, build_id

    def test_execute_chunk_hands_off_when_readonly_push_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_p, _repo_dir, bare_remote, build_id = self._setup_supervisor_env(tmp_path, monkeypatch, with_origin=True)
        sup = forge.ForgeSupervisor(db_path=db_p)
        with forge.get_db_connection(db_p) as conn:
            chunk_row = conn.execute("SELECT * FROM forge_chunks WHERE build_id = ?", (build_id,)).fetchone()

        with (
            mock.patch.object(forge, "dispatch_build_handoff_to_origin", return_value=True) as mock_handoff,
            mock.patch.object(forge, "dispatch_build_completion_to_origin") as mock_complete,
            mock.patch.object(forge, "dispatch_build_failure_to_origin") as mock_fail,
            mock.patch.object(forge, "_propagate_build_branches") as mock_prop,
            mock.patch.object(forge, "_maybe_trigger_post_merge_autodeploy") as mock_autodeploy,
        ):
            ok = sup.execute_chunk_in_worktree(build_id, chunk_row)

        assert ok is True
        mock_handoff.assert_called_once_with(build_id, db_path=db_p)
        mock_complete.assert_not_called()
        mock_fail.assert_not_called()
        mock_prop.assert_not_called()
        mock_autodeploy.assert_not_called()

        with forge.get_db_connection(db_p) as conn:
            b_row = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
            c_row = conn.execute("SELECT * FROM forge_chunks WHERE id = ?", (chunk_row["id"],)).fetchone()

        expected_branch = f"forge/ro-preserved-{chunk_row['id']}"
        assert b_row["status"] == "completed"
        assert c_row["status"] == "merged"
        assert c_row["branch_name"] == expected_branch
        assert c_row["last_error"] == ""
        plan_meta = json.loads(b_row["plan_json"])
        assert plan_meta["ro_preserved_branch"] == expected_branch
        assert plan_meta["ro_readonly_paths"] == ["feature.py"]
        assert plan_meta["default_branch"] == "main"
        assert plan_meta["ro_preserved_sha"]

        remote_sha = subprocess.run(
            ["git", "rev-parse", f"refs/heads/{expected_branch}"],
            cwd=str(bare_remote),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert remote_sha == plan_meta["ro_preserved_sha"]

    def test_execute_chunk_fails_with_non_retryable_when_readonly_push_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_p, _repo_dir, _bare_remote, build_id = self._setup_supervisor_env(tmp_path, monkeypatch, with_origin=False)
        sup = forge.ForgeSupervisor(db_path=db_p)
        with forge.get_db_connection(db_p) as conn:
            chunk_row = conn.execute("SELECT * FROM forge_chunks WHERE build_id = ?", (build_id,)).fetchone()

        with (
            mock.patch.object(forge, "dispatch_build_handoff_to_origin") as mock_handoff,
            mock.patch.object(forge, "dispatch_build_failure_to_origin", return_value=True) as mock_fail,
        ):
            ok = sup.execute_chunk_in_worktree(build_id, chunk_row)

        assert ok is False
        mock_handoff.assert_not_called()
        mock_fail.assert_called_once_with(build_id, db_path=db_p)

        with forge.get_db_connection(db_p) as conn:
            b_row = conn.execute("SELECT * FROM forge_builds WHERE id = ?", (build_id,)).fetchone()
            c_row = conn.execute("SELECT * FROM forge_chunks WHERE id = ?", (chunk_row["id"],)).fetchone()

        assert b_row["status"] == "failed"
        assert c_row["status"] == "failed"
        assert "[NON_RETRYABLE_READONLY_MOUNT]" in c_row["last_error"]


class TestLandPreservedBranch:
    def test_land_by_build_id_creates_merges_pr_and_pulls(self, tmp_path: Path) -> None:
        db_p = tmp_path / "forge.db"
        repo_dir = tmp_path / "writable_repo"
        repo_dir.mkdir()
        _insert_handoff_test_build(
            db_p,
            build_id="fg-999-land",
            repo_path=str(repo_dir),
            preserved_branch="forge/ro-preserved-fg-999-land-c0",
            default_branch="main",
        )

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *args, **kwargs):
            calls.append(cmd)
            if cmd[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="[]", stderr="")
            if cmd[1:3] == ["pr", "create"]:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="https://github.com/org/repo/pull/77\n", stderr=""
                )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            res = forge.land_preserved_branch("fg-999-land", db_path=db_p)

        assert res["ok"] is True
        assert res["build_id"] == "fg-999-land"
        assert res["branch"] == "forge/ro-preserved-fg-999-land-c0"
        assert res["default_branch"] == "main"
        assert res["method"] == "gh_pr"
        assert res["pr_number"] == 77
        assert res["pr_url"] == "https://github.com/org/repo/pull/77"
        assert calls == [
            ["git", "fetch", "origin", "forge/ro-preserved-fg-999-land-c0"],
            ["/usr/bin/gh", "pr", "list", "--head", "forge/ro-preserved-fg-999-land-c0", "--state", "open", "--json", "number,url"],
            [
                "/usr/bin/gh",
                "pr",
                "create",
                "--base",
                "main",
                "--head",
                "forge/ro-preserved-fg-999-land-c0",
                "--title",
                "Read-Only Handoff Build",
                "--body",
                "Build ID: `fg-999-land`\n\nLand verified FORGE preserved branch `forge/ro-preserved-fg-999-land-c0` onto `main`.",
            ],
            ["/usr/bin/gh", "pr", "merge", "77", "--merge", "--delete-branch"],
            ["git", "pull", "--ff-only", "origin", "main"],
        ]

    def test_land_reuses_existing_open_pr(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *args, **kwargs):
            calls.append(cmd)
            if cmd[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps([{"number": 55, "url": "https://github.com/org/repo/pull/55"}]),
                    stderr="",
                )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            res = forge.land_preserved_branch(
                "forge/ro-preserved-chunk-55",
                repo_dir=tmp_path,
                default_branch="main",
            )

        assert res["ok"] is True
        assert res["pr_number"] == 55
        assert res["pr_url"] == "https://github.com/org/repo/pull/55"
        assert not any(c[1:3] == ["pr", "create"] for c in calls)
        assert ["/usr/bin/gh", "pr", "merge", "55", "--merge", "--delete-branch"] in calls

    def test_land_ff_only_skips_gh_and_pulls(self, tmp_path: Path) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *args, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

        with (
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            res = forge.land_preserved_branch(
                "forge/ro-preserved-chunk-ff",
                repo_dir=tmp_path,
                default_branch="dev",
                ff_only=True,
            )

        assert res["ok"] is True
        assert res["method"] == "ff_only"
        assert calls == [
            ["git", "fetch", "origin", "forge/ro-preserved-chunk-ff"],
            ["git", "merge", "--ff-only", "origin/forge/ro-preserved-chunk-ff"],
            ["git", "pull", "--ff-only", "origin", "dev"],
        ]

    def test_land_propagates_fetch_error_and_cli_exits_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def fake_run(cmd: list[str], *args, **kwargs):
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=128,
                stdout="",
                stderr="fatal: couldn't find remote ref forge/ro-preserved-missing",
            )

        monkeypatch.setattr(sys, "argv", ["forge.py", "land", "forge/ro-preserved-missing", "--repo", str(tmp_path), "--default-branch", "main"])
        with (
            mock.patch("subprocess.run", side_effect=fake_run),
            pytest.raises(SystemExit) as exc_info,
        ):
            forge.main()

        assert exc_info.value.code == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert "git fetch origin forge/ro-preserved-missing failed" in out["error"]
