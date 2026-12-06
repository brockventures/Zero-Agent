"""Unit tests for optional wake_prompt and failure-gated continuation on FORGE Decision Cards."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

import tools.forge as forge_mod


@pytest.fixture
def isolated_db(tmp_path):
    """Initialize an isolated SQLite forge_decisions database."""
    db_path = tmp_path / "test_forge_wake.db"
    forge_mod.init_forge_db(db_path)
    return db_path


def test_init_forge_db_migrates_legacy_decisions_table_with_wake_prompt(tmp_path):
    """init_forge_db adds wake_prompt column idempotently to legacy forge_decisions tables."""
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE forge_decisions (
                id TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                handler_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER,
                is_private INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL,
                resolved_at REAL,
                receipt_text TEXT NOT NULL DEFAULT ''
            );
            """
        )

    forge_mod.init_forge_db(db_path)
    with forge_mod.get_db_connection(db_path) as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(forge_decisions)").fetchall()}
    assert "wake_prompt" in cols


def test_stage_decision_and_card_persist_wake_prompt(isolated_db):
    """stage_decision and stage_decision_card strip and persist optional wake_prompt."""
    res1 = forge_mod.stage_decision(
        category="ops",
        title="Run Check",
        summary="Run check with follow-up wake.",
        handler_type="shell",
        payload={"command": "echo ok"},
        db_path=isolated_db,
        wake_prompt="  Follow up after check passes.  ",
    )
    res2 = forge_mod.stage_decision_card(
        category="ops",
        title="Run Check Card",
        summary="Run check card with follow-up wake.",
        handler_type="shell",
        payload={"command": "echo ok"},
        db_path=isolated_db,
        wake_prompt="Follow up from alias.",
    )

    with forge_mod.get_db_connection(isolated_db) as conn:
        row1 = conn.execute("SELECT wake_prompt FROM forge_decisions WHERE id = ?", (res1["decision_id"],)).fetchone()
        row2 = conn.execute("SELECT wake_prompt FROM forge_decisions WHERE id = ?", (res2["decision_id"],)).fetchone()

    assert row1["wake_prompt"] == "Follow up after check passes."
    assert row2["wake_prompt"] == "Follow up from alias."


def test_stage_decision_wake_prompt_validation_bounds_and_types(isolated_db):
    """wake_prompt enforces string type and 4000-character ceiling after stripping."""
    with pytest.raises(ValueError, match="must be a string"):
        forge_mod.stage_decision(
            category="ops",
            title="Bad Type",
            summary="Invalid wake_prompt type.",
            handler_type="shell",
            payload={"command": "echo ok"},
            db_path=isolated_db,
            wake_prompt=12345,  # type: ignore[arg-type]
        )

    ok_4000 = forge_mod.stage_decision(
        category="ops",
        title="Exact Bound",
        summary="Exact 4000-char wake prompt.",
        handler_type="wake",
        payload={},
        db_path=isolated_db,
        wake_prompt="x" * 4000,
    )
    assert ok_4000["ok"] is True

    with pytest.raises(ValueError, match="4000"):
        forge_mod.stage_decision(
            category="ops",
            title="Too Long",
            summary="Exceeds 4000-char wake prompt.",
            handler_type="wake",
            payload={},
            db_path=isolated_db,
            wake_prompt="x" * 4001,
        )


@pytest.mark.parametrize("bad_handler", ["noop", "NOOP", "approval", "APPROVAL"])
def test_stage_decision_still_rejects_noop_and_approval_with_wake_prompt(isolated_db, bad_handler):
    """noop and approval remain prohibited even if wake_prompt is supplied."""
    with pytest.raises(ValueError, match="No-op Decision Cards"):
        forge_mod.stage_decision(
            category="ops",
            title="No-op Blocked",
            summary="Should remain blocked.",
            handler_type=bad_handler,
            payload={},
            db_path=isolated_db,
            wake_prompt="Continue anyway",
        )


@pytest.mark.parametrize("empty_wake", [None, "", "   ", "\n\t"])
@pytest.mark.parametrize("wake_handler", ["wake", "WAKE"])
def test_stage_decision_rejects_wake_handler_without_non_empty_prompt(isolated_db, wake_handler, empty_wake):
    """handler_type='wake' requires a non-empty wake_prompt."""
    with pytest.raises(ValueError, match="requires a non-empty 'wake_prompt'"):
        forge_mod.stage_decision(
            category="ops",
            title="Empty Wake",
            summary="Missing wake prompt.",
            handler_type=wake_handler,
            payload={},
            db_path=isolated_db,
            wake_prompt=empty_wake,
        )


def test_pure_wake_handler_clarity_and_execution(isolated_db):
    """Pure wake handler produces clear Approve Action line and executes deterministically."""
    staged = forge_mod.stage_decision(
        category="workflow",
        title="Choose Next Branch",
        summary="Proceed with option A.",
        handler_type="wake",
        payload={},
        db_path=isolated_db,
        wake_prompt="Execute Option A follow-up plan.",
    )
    did = staged["decision_id"]

    with forge_mod.get_db_connection(isolated_db) as conn:
        row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert "**Approve Action:**" in row["summary"]
    assert "Execute wake" not in row["summary"]
    assert "Trigger follow-up agent continuation" in row["summary"]

    res = forge_mod.execute_approval_card(did, db_path=isolated_db)
    assert res["ok"] is True
    assert res["status"] == "approved"
    assert res["receipt"] == "Wake prompt queued"
    assert res["wake_prompt"] == "Execute Option A follow-up plan."
    assert "wake_prompt_suppressed" not in res


def test_shell_action_success_emits_wake_prompt_and_failure_suppresses_it(isolated_db):
    """Successful shell action returns wake_prompt; failed shell action suppresses wake_prompt."""
    ok_card = forge_mod.stage_decision(
        category="ops",
        title="Passing Shell",
        summary="Run passing command.",
        handler_type="shell",
        payload={"command": "echo done"},
        db_path=isolated_db,
        wake_prompt="Verify downstream deployment.",
    )
    ok_res = forge_mod.execute_approval_card(ok_card["decision_id"], db_path=isolated_db)
    assert ok_res["ok"] is True
    assert ok_res["status"] == "approved"
    assert ok_res["wake_prompt"] == "Verify downstream deployment."
    assert "wake_prompt_suppressed" not in ok_res

    fail_card = forge_mod.stage_decision(
        category="ops",
        title="Failing Shell",
        summary="Run failing command.",
        handler_type="shell",
        payload={"command": "exit 2"},
        db_path=isolated_db,
        wake_prompt="Should be suppressed on failure.",
    )
    fail_res = forge_mod.execute_approval_card(fail_card["decision_id"], db_path=isolated_db)
    assert fail_res["ok"] is False
    assert fail_res["status"] == "failed"
    assert "wake_prompt" not in fail_res
    assert fail_res["wake_prompt_suppressed"] is True


def test_action_without_wake_prompt_omits_wake_keys(isolated_db):
    """Cards without wake_prompt omit both wake_prompt and wake_prompt_suppressed."""
    card = forge_mod.stage_decision(
        category="ops",
        title="Plain Shell",
        summary="No wake prompt attached.",
        handler_type="shell",
        payload={"command": "echo plain"},
        db_path=isolated_db,
    )
    res = forge_mod.execute_approval_card(card["decision_id"], db_path=isolated_db)
    assert res["ok"] is True
    assert "wake_prompt" not in res
    assert "wake_prompt_suppressed" not in res


def test_fenced_execution_omits_wake_prompt(isolated_db, monkeypatch):
    """If completion is fenced out mid-execution, wake_prompt is not emitted."""
    card = forge_mod.stage_decision(
        category="ops",
        title="Fenced Card",
        summary="Simulate concurrent state change during execution.",
        handler_type="shell",
        payload={"command": "echo ok"},
        db_path=isolated_db,
        wake_prompt="Must not wake when fenced out.",
    )
    did = card["decision_id"]

    orig_run = forge_mod.subprocess.run

    def _mutate_during_run(cmd, *args, **kwargs):
        if isinstance(cmd, str) and "echo ok" in cmd:
            with forge_mod.get_db_connection(isolated_db) as conn:
                conn.execute(
                    "UPDATE forge_decisions SET status = 'dismissed', receipt_text = 'Superseded' WHERE id = ?",
                    (did,),
                )
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(forge_mod.subprocess, "run", _mutate_during_run)
    res = forge_mod.execute_approval_card(did, db_path=isolated_db)
    assert res["ok"] is False
    assert res["fenced"] is True
    assert "wake_prompt" not in res
    assert "wake_prompt_suppressed" not in res


def test_dismiss_decision_is_quiet_with_wake_prompt(isolated_db):
    """Dismissing a Decision Card with wake_prompt succeeds quietly without emitting wake_prompt."""
    card = forge_mod.stage_decision(
        category="workflow",
        title="Dismissable Wake Card",
        summary="Option that user dismisses.",
        handler_type="wake",
        payload={},
        db_path=isolated_db,
        wake_prompt="Never emit on dismiss.",
    )
    res = forge_mod.dismiss_decision(card["decision_id"], note="Not needed", db_path=isolated_db)
    assert res["ok"] is True
    assert res["status"] == "dismissed"
    assert "wake_prompt" not in res
    assert "wake_prompt_suppressed" not in res


def test_cli_stage_decision_accepts_wake_prompt_flag(isolated_db, monkeypatch, capsys):
    """CLI stage-decision --wake-prompt forwards wake_prompt to stage_decision."""
    orig_stage = forge_mod.stage_decision

    def _stage_into_isolated(*args, **kwargs):
        kwargs["db_path"] = isolated_db
        return orig_stage(*args, **kwargs)

    monkeypatch.setattr(forge_mod, "stage_decision", _stage_into_isolated)
    monkeypatch.setattr(forge_mod, "clear_offload_dispatched", lambda: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "forge.py",
            "stage-decision",
            "--category",
            "ops",
            "--title",
            "CLI Wake Card",
            "--summary",
            "Staged via CLI",
            "--handler",
            "wake",
            "--payload",
            "{}",
            "--wake-prompt",
            "Resume via CLI wake prompt",
        ],
    )
    forge_mod.main()
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    with forge_mod.get_db_connection(isolated_db) as conn:
        row = conn.execute("SELECT wake_prompt FROM forge_decisions WHERE id = ?", (out["decision_id"],)).fetchone()
    assert row["wake_prompt"] == "Resume via CLI wake prompt"
