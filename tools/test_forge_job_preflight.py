"""Unit tests for FORGE detached job pre-flight validation and .env hydration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from tools import forge

# ---------------------------------------------------------------------------
# _load_dotenv_defaults tests
# ---------------------------------------------------------------------------


def test_load_dotenv_defaults_parsing_and_non_overwrite(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Full-line comment\n"
        "\n"
        "SIMPLE=hello\n"
        "export EXPORTED_KEY=world\n"
        "EQUALS_VAL=abc=def==123\n"
        'DOUBLE_QUOTED="value # with hash" # trailing comment\n'
        "SINGLE_QUOTED='single # hash' # trailing comment\n"
        "INLINE_COMMENT=clean_val   # should be stripped\n"
        "EXISTING_NONEMPTY=from_dotenv\n"
        "EXISTING_EMPTY=filled_from_dotenv\n"
        "INVALID LINE WITHOUT EQUALS\n"
        "123BADKEY=ignored\n",
        encoding="utf-8",
    )

    env: dict[str, str] = {
        "EXISTING_NONEMPTY": "already_set",
        "EXISTING_EMPTY": "",
    }
    missing_file = tmp_path / "does_not_exist.env"

    result = forge._load_dotenv_defaults(env, dotenv_paths=(missing_file, env_file))

    assert result is env
    assert env["SIMPLE"] == "hello"
    assert env["EXPORTED_KEY"] == "world"
    assert env["EQUALS_VAL"] == "abc=def==123"
    assert env["DOUBLE_QUOTED"] == "value # with hash"
    assert env["SINGLE_QUOTED"] == "single # hash"
    assert env["INLINE_COMMENT"] == "clean_val"
    assert env["EXISTING_NONEMPTY"] == "already_set"
    assert env["EXISTING_EMPTY"] == "filled_from_dotenv"
    assert "123BADKEY" not in env


# ---------------------------------------------------------------------------
# preflight_validate_detached_job tests
# ---------------------------------------------------------------------------


def test_preflight_rejects_empty_and_oversized_commands() -> None:
    ok_empty, reason_empty = forge.preflight_validate_detached_job("   \n\t ")
    assert not ok_empty
    assert "empty" in reason_empty.lower()

    big_cmd = "echo " + ("a" * 110_005)
    ok_big, reason_big = forge.preflight_validate_detached_job(big_cmd)
    assert not ok_big
    assert "110,000" in reason_big
    assert "script file" in reason_big.lower() or "stdin" in reason_big.lower()

    # Multi-byte UTF-8 characters pushing byte length past 110,000 while char length < 110,000
    utf8_cmd = "echo " + ("🔥" * 30_000)  # 120,000+ UTF-8 bytes
    ok_utf8, reason_utf8 = forge.preflight_validate_detached_job(utf8_cmd)
    assert not ok_utf8
    assert "bytes" in reason_utf8.lower()


def test_preflight_valid_python_scripts_and_flags(tmp_path: Path) -> None:
    script = tmp_path / "good_job.py"
    script.write_text("x = 1 + 2\nprint(x)\n", encoding="utf-8")

    subdir = tmp_path / "sub"
    subdir.mkdir()
    nested = subdir / "nested.py"
    nested.write_text("def run():\n    return 42\n", encoding="utf-8")

    commands = [
        f"python3 {script}",
        f"FOO=1 BAR=two /usr/bin/python3 -u -B -O -E -s -W ignore -X utf8 {script} --flag 1",
        f"cd {subdir} && python3 nested.py",
        f"cd {subdir}&&python nested.py --verbose",
        "python3 -c 'print(123)'",
        "python3 -m json.tool /dev/null",
        "python3 $DYNAMIC_SCRIPT.py",
        "python3 scripts/*.py",
        "echo 'unclosed quote but shell complex && python3 -c \"ok\"",
    ]
    for cmd in commands:
        ok, reason = forge.preflight_validate_detached_job(
            cmd,
            cwd=tmp_path,
            env={},
            dotenv_paths=(),
            modal_config_path=tmp_path / "no_modal.toml",
        )
        assert ok, f"Expected pass for {cmd!r}, got: {reason}"


def test_preflight_missing_python_script_fails(tmp_path: Path) -> None:
    ok, reason = forge.preflight_validate_detached_job(
        "python3 -u missing_script.py --arg 1",
        cwd=tmp_path,
        env={},
        dotenv_paths=(),
    )
    assert not ok
    assert "not found" in reason.lower()
    assert "missing_script.py" in reason


def test_preflight_python_syntax_error_reports_file_and_line(tmp_path: Path) -> None:
    bad_script = tmp_path / "broken.py"
    bad_script.write_text("x = 1\ny = 2\ndef broken(:\n    pass\n", encoding="utf-8")

    ok, reason = forge.preflight_validate_detached_job(
        "python3 broken.py",
        cwd=tmp_path,
        env={},
        dotenv_paths=(),
    )
    assert not ok
    assert "SyntaxError" in reason
    assert "broken.py" in reason
    assert "line 3" in reason


def test_preflight_modal_missing_auth_fails_for_cli_and_import(tmp_path: Path) -> None:
    modal_script = tmp_path / "run_modal.py"
    modal_script.write_text("import modal\napp = modal.App('demo')\n", encoding="utf-8")

    from_modal_script = tmp_path / "run_from_modal.py"
    from_modal_script.write_text("from modal import App\n", encoding="utf-8")

    missing_cfg = tmp_path / "nonexistent.modal.toml"

    for cmd in (
        f"python3 {modal_script}",
        f"python3 {from_modal_script}",
        ".venv/modal run tools/modal_verify.py",
        "modal run tools/modal_verify.py",
        "python3 -m modal run tools/modal_verify.py",
    ):
        ok, reason = forge.preflight_validate_detached_job(
            cmd,
            cwd=tmp_path,
            env={},
            dotenv_paths=(),
            modal_config_path=missing_cfg,
        )
        assert not ok, f"Expected Modal auth failure for {cmd!r}"
        assert "MODAL_TOKEN_ID" in reason
        assert "MODAL_TOKEN_SECRET" in reason


def test_preflight_modal_commented_import_does_not_trigger_auth(tmp_path: Path) -> None:
    script = tmp_path / "comment_only.py"
    script.write_text("# import modal\n# from modal import App\nprint('ok')\n", encoding="utf-8")

    ok, reason = forge.preflight_validate_detached_job(
        f"python3 {script}",
        cwd=tmp_path,
        env={},
        dotenv_paths=(),
        modal_config_path=tmp_path / "missing.toml",
    )
    assert ok, f"Commented modal import should not fail preflight: {reason}"


def test_preflight_modal_passes_when_hydrated_from_dotenv_or_config(tmp_path: Path) -> None:
    modal_script = tmp_path / "run_modal.py"
    modal_script.write_text("import modal\n", encoding="utf-8")

    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "MODAL_TOKEN_ID=ak-test-token-id\nMODAL_TOKEN_SECRET=as-test-token-secret\n",
        encoding="utf-8",
    )
    missing_cfg = tmp_path / "missing.toml"

    ok_env, reason_env = forge.preflight_validate_detached_job(
        f"python3 {modal_script}",
        cwd=tmp_path,
        env={},
        dotenv_paths=(dotenv_file,),
        modal_config_path=missing_cfg,
    )
    assert ok_env, f"Expected Modal preflight to pass via .env hydration: {reason_env}"

    # Also verify MODAL_CONFIG_PATH env var works when modal_config_path is None
    cfg_file = tmp_path / "custom_modal.toml"
    cfg_file.write_text("[default]\ntoken_id = 'ak-1'\n", encoding="utf-8")
    ok_cfg, reason_cfg = forge.preflight_validate_detached_job(
        f"python3 {modal_script}",
        cwd=tmp_path,
        env={"MODAL_CONFIG_PATH": str(cfg_file)},
        dotenv_paths=(),
        modal_config_path=None,
    )
    assert ok_cfg, f"Expected Modal preflight to pass via MODAL_CONFIG_PATH: {reason_cfg}"


# ---------------------------------------------------------------------------
# start_job() & CLI integration tests
# ---------------------------------------------------------------------------


def test_start_job_preflight_failure_creates_no_artifacts_or_db_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_dir = tmp_path / "detached_tasks"
    db_path = tmp_path / "forge.db"
    batch_state = tmp_path / "batch_state.json"
    batch_state.write_text(json.dumps({"offload_dispatched": True}), encoding="utf-8")

    monkeypatch.setattr(forge, "TASKS_DIR", tasks_dir)

    with pytest.raises(ValueError, match="missing_target\\.py"):
        forge.start_job(
            command="python3 missing_target.py",
            cwd=str(tmp_path),
            name="Broken Job",
            db_path=db_path,
            batch_state_path=batch_state,
        )

    # No task directory or DB should have been created before preflight failed
    assert not tasks_dir.exists()
    assert not db_path.exists()
    # Offload lock flag should be cleared on failure
    assert json.loads(batch_state.read_text(encoding="utf-8")).get("offload_dispatched") is False


def test_start_job_skip_preflight_bypasses_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_dir = tmp_path / "detached_tasks"
    db_path = tmp_path / "forge.db"
    batch_state = tmp_path / "batch_state.json"

    monkeypatch.setattr(forge, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(forge, "sync_forge_channel_header", lambda **kwargs: None)

    fake_proc = MagicMock()
    fake_proc.pid = 424242

    with patch.object(forge.subprocess, "Popen", return_value=fake_proc) as mock_popen:
        meta = forge.start_job(
            command="python3 missing_target.py",
            cwd=str(tmp_path),
            name="Bypassed Job",
            db_path=db_path,
            batch_state_path=batch_state,
            skip_preflight=True,
        )

    assert mock_popen.called
    assert meta["worker_pid"] == 424242
    persisted = forge._read_job_meta(meta["task_id"], db_path=db_path)
    assert persisted is not None
    assert persisted["worker_pid"] == 424242
    assert persisted["command"] == "python3 missing_target.py"


def test_cli_job_start_passes_skip_preflight_flag(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    captured: dict = {}

    def fake_start_job(**kwargs):
        captured.update(kwargs)
        return {"task_id": "dt-test", "status": "starting"}

    monkeypatch.setattr(forge, "start_job", fake_start_job)
    monkeypatch.setattr(
        sys,
        "argv",
        ["forge.py", "job", "start", "--command", "python3 missing.py", "--skip-preflight"],
    )
    forge.main()
    out = capsys.readouterr().out
    assert '"task_id": "dt-test"' in out
    assert captured["skip_preflight"] is True


def test_run_job_worker_locked_hydrates_dotenv_into_worker_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge.db"
    log_file = tmp_path / "run.log"
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "MODAL_TOKEN_ID=ak-hydrated\nMODAL_TOKEN_SECRET=as-hydrated\n",
        encoding="utf-8",
    )

    # Point _load_dotenv_defaults default path at tmp_path/.env via wrapper
    orig_loader = forge._load_dotenv_defaults

    def patched_loader(env, dotenv_paths=None):
        return orig_loader(env, dotenv_paths=(dotenv_file,))

    monkeypatch.setattr(forge, "_load_dotenv_defaults", patched_loader)
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    monkeypatch.setattr(forge, "_is_prod_forge_env", lambda *a, **k: False)
    monkeypatch.setattr(forge, "sync_forge_channel_header", lambda **k: None)

    captured_env: dict[str, str] = {}

    class DummyProc:
        pid = 99999

        def wait(self, timeout=None):
            return 0

    def fake_popen(*args, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        return DummyProc()

    meta = {
        "task_id": "dt-env-test",
        "name": "Env Hydration Test",
        "command": "echo ok",
        "channel": "zero-chat",
        "timeout": 30,
        "cwd": str(tmp_path),
        "status": "starting",
        "notify_on_success": False,
        "synthesize": False,
        "log_file": str(log_file),
    }
    forge._write_job_meta("dt-env-test", meta, db_path=db_path)

    with patch.object(forge.subprocess, "Popen", side_effect=fake_popen):
        forge._run_job_worker_locked("dt-env-test", meta, db_path=db_path)

    assert captured_env.get("MODAL_TOKEN_ID") == "ak-hydrated"
    assert captured_env.get("MODAL_TOKEN_SECRET") == "as-hydrated"
