from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import vault_sync  # noqa: E402


def test_run_git_sets_create_no_window_on_windows(tmp_path: Path) -> None:
    fake_proc = subprocess.CompletedProcess(args=["git", "status"], returncode=0, stdout="", stderr="")
    expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    with (
        patch.object(vault_sync.os, "name", "nt"),
        patch.object(vault_sync.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        res = vault_sync._run_git(["status", "--porcelain"], tmp_path, text=True, timeout=15)

    assert res is fake_proc
    mock_run.assert_called_once_with(
        ["git", "status", "--porcelain"],
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        creationflags=expected_flag,
    )


def test_run_git_omits_creationflags_on_posix(tmp_path: Path) -> None:
    fake_proc = subprocess.CompletedProcess(args=["git", "status"], returncode=0, stdout="", stderr="")

    with (
        patch.object(vault_sync.os, "name", "posix"),
        patch.object(vault_sync.subprocess, "run", return_value=fake_proc) as mock_run,
    ):
        res = vault_sync._run_git(["status"], tmp_path)

    assert res is fake_proc
    _, kwargs = mock_run.call_args
    assert "creationflags" not in kwargs
