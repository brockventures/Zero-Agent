#!/usr/bin/env python3
# ruff: noqa
"""
test_forge_decisions.py — Unit Tests for Decision Card Validation and Channel History Logging

Verifies:
1. Rejection of blank / whitespace / invalid titles and summaries in stage_decision().
2. Rejection of empty or invalid shell command payloads in stage_decision().
3. Pre-flight validation in _post_decision_card_rest() against DB corruption or empty fields.
4. Correct logging of non-blank card summaries in channel_history after successful Discord posting.
5. channel_history.record_message() rejection of empty content and backfill logic.
"""

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

from collections import deque
import json
import sqlite3
import threading
import time
from unittest.mock import MagicMock
import pytest

import tools.channel_history as ch
import tools.forge as forge_mod


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolate SQLite database and channel history storage for testing."""
    test_db = tmp_path / "test_forge_decisions.db"
    forge_mod.init_forge_db(test_db)

    test_hist_file = tmp_path / "test_channel_history.json"
    monkeypatch.setattr(ch, "CHANNEL_HISTORY_FILE", test_hist_file)
    monkeypatch.setattr(ch, "_history_store", {})
    monkeypatch.setattr(ch, "_seen_watermarks", {})
    monkeypatch.setattr(ch, "_history_loaded", True)

    return {"db_path": test_db, "hist_file": test_hist_file}


# ---------------------------------------------------------------------------
# 1. stage_decision() validation tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_title", ["", "   ", "\t\n", None, 123])
def test_stage_decision_rejects_blank_or_invalid_title(isolated_env, bad_title):
    """stage_decision must raise ValueError when title is empty, whitespace, or non-string."""
    with pytest.raises(ValueError, match="Decision Card 'title' must be a non-empty string"):
        forge_mod.stage_decision(
            category="test",
            title=bad_title,
            summary="A valid card summary.",
            handler_type="bridge_reload",
            payload={"build_id": "fg-test"},
            db_path=isolated_env["db_path"],
        )


@pytest.mark.parametrize("bad_summary", ["", "   ", "\t\n", None, 456])
def test_stage_decision_rejects_blank_or_invalid_summary(isolated_env, bad_summary):
    """stage_decision must raise ValueError before action clarity synthesis when summary is blank."""
    with pytest.raises(ValueError, match="Decision Card 'summary' must be a non-empty string"):
        forge_mod.stage_decision(
            category="test",
            title="Valid Title",
            summary=bad_summary,
            handler_type="bridge_reload",
            payload={"build_id": "fg-test"},
            db_path=isolated_env["db_path"],
        )


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"command": ""},
        {"command": "   "},
        {"command": None},
        {"command": 999},
    ],
)
def test_stage_decision_rejects_empty_shell_command(isolated_env, bad_payload):
    """stage_decision must raise ValueError when shell handler payload lacks a non-empty command."""
    with pytest.raises(ValueError, match="requires a non-empty 'command' in payload"):
        forge_mod.stage_decision(
            category="ops",
            title="Run Command",
            summary="Execute shell script.",
            handler_type="shell",
            payload=bad_payload,
            db_path=isolated_env["db_path"],
        )


def test_stage_decision_normalizes_shell_handler_case(isolated_env):
    """Shell payload validation applies regardless of handler_type case (e.g. 'SHELL', ' Bash ')."""
    with pytest.raises(ValueError, match="requires a non-empty 'command' in payload"):
        forge_mod.stage_decision(
            category="ops",
            title="Run Uppercase Shell",
            summary="Execute uppercase shell.",
            handler_type="  SHELL  ",
            payload={"command": ""},
            db_path=isolated_env["db_path"],
        )


def test_stage_decision_rejects_non_dict_payload(isolated_env):
    """stage_decision must raise ValueError if payload is not a dictionary."""
    with pytest.raises(ValueError, match="Decision Card 'payload' must be a dictionary"):
        forge_mod.stage_decision(
            category="ops",
            title="Invalid Payload Type",
            summary="Payload is a list instead of dict.",
            handler_type="shell",
            payload=["not", "a", "dict"],  # type: ignore
            db_path=isolated_env["db_path"],
        )


def test_stage_decision_rejects_noop_and_approval(isolated_env):
    """stage_decision must reject no-op and approval handlers."""
    for h in ("noop", "NOOP", "approval", "APPROVAL"):
        with pytest.raises(ValueError, match="No-op Decision Cards"):
            forge_mod.stage_decision(
                category="test",
                title="No-op Card",
                summary="Should be rejected.",
                handler_type=h,
                payload={},
                db_path=isolated_env["db_path"],
            )


# ---------------------------------------------------------------------------
# 2. _post_decision_card_rest() validation tests
# ---------------------------------------------------------------------------

def test_post_decision_card_rest_rejects_blank_db_title(isolated_env, monkeypatch):
    """_post_decision_card_rest must raise ValueError if DB row contains a blank title."""
    db_path = isolated_env["db_path"]
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json, channel_id, is_private, status, expires_at, created_at
            ) VALUES ('dec-corrupt-title', 'ops', '   ', 'Valid summary.', 'bridge_reload', '{}', 123456, 1, 'pending', 9999999999, 1000)
            """
        )

    with pytest.raises(ValueError, match="invalid or blank 'title'"):
        forge_mod._post_decision_card_rest("dec-corrupt-title", db_path=db_path, token="test-token")


def test_post_decision_card_rest_rejects_blank_db_summary(isolated_env, monkeypatch):
    """_post_decision_card_rest must raise ValueError if DB row contains a blank summary."""
    db_path = isolated_env["db_path"]
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json, channel_id, is_private, status, expires_at, created_at
            ) VALUES ('dec-corrupt-summary', 'ops', 'Valid Title', '', 'bridge_reload', '{}', 123456, 1, 'pending', 9999999999, 1000)
            """
        )

    with pytest.raises(ValueError, match="invalid or blank 'summary'"):
        forge_mod._post_decision_card_rest("dec-corrupt-summary", db_path=db_path, token="test-token")


def test_post_decision_card_rest_rejects_empty_shell_command_in_db(isolated_env, monkeypatch):
    """_post_decision_card_rest must raise ValueError if DB row for shell handler has empty command."""
    db_path = isolated_env["db_path"]
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json, channel_id, is_private, status, expires_at, created_at
            ) VALUES ('dec-corrupt-cmd', 'ops', 'Valid Title', 'Valid summary', 'shell', '{"command": ""}', 123456, 1, 'pending', 9999999999, 1000)
            """
        )

    with pytest.raises(ValueError, match="invalid shell payload"):
        forge_mod._post_decision_card_rest("dec-corrupt-cmd", db_path=db_path, token="test-token")


# ---------------------------------------------------------------------------
# 3. Successful posting & Channel History logging tests
# ---------------------------------------------------------------------------

def test_post_decision_card_logs_non_blank_summary_in_channel_history(isolated_env, monkeypatch):
    """When a Decision Card is posted to Discord, its title and summary are logged to channel_history."""
    db_path = isolated_env["db_path"]
    channel_id = forge_mod.ZERO_CHAT_CHANNEL_ID

    staged = forge_mod.stage_decision(
        category="deploy",
        title="Deploy Hotfix v2",
        summary="Deploy hotfix container to Host 2 NAS.",
        handler_type="docker_compose",
        payload={"service": "hotfix", "action": "up -d"},
        channel_id=channel_id,
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"id": "9876543210123"}
    monkeypatch.setattr(forge_mod.requests, "post", lambda *a, **kw: mock_resp)

    msg_id = forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-bot-token")
    assert msg_id == 9876543210123

    # Verify channel history contains non-blank summary
    messages = ch.get_recent_messages(channel_id, limit=5)
    assert len(messages) >= 1

    entry = next(m for m in messages if m.get("id") == 9876543210123)
    assert entry["author"] == "Zero"
    assert entry["is_bot"] is True
    assert "Deploy Hotfix v2" in entry["content"]
    assert "Deploy hotfix container to Host 2 NAS" in entry["content"]
    assert "**Approve Action:**" in entry["content"]

    # Verify formatted context is not blank
    context = ch.format_channel_context(channel_id, limit=5)
    assert "Deploy Hotfix v2" in context
    assert "Zero (bot):" in context
    assert "Zero (bot): \n" not in context


def test_post_decision_card_rest_resilient_to_history_logging_failure(isolated_env, monkeypatch):
    """If recording in channel history fails, _post_decision_card_rest still returns the valid msg_id."""
    db_path = isolated_env["db_path"]
    staged = forge_mod.stage_decision(
        category="ops",
        title="Safe Card",
        summary="Summary for card.",
        handler_type="bridge_reload",
        payload={"build_id": "test-resilient"},
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"id": "1122334455"}
    monkeypatch.setattr(forge_mod.requests, "post", lambda *a, **kw: mock_resp)

    # Monkeypatch record_message to raise an unexpected error
    monkeypatch.setattr(ch, "record_message", MagicMock(side_effect=RuntimeError("Disk full")))

    # Should not raise; should return msg_id cleanly
    msg_id = forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-bot-token")
    assert msg_id == 1122334455


# ---------------------------------------------------------------------------
# 4. channel_history.record_message() unit tests
# ---------------------------------------------------------------------------

def test_record_message_skips_empty_content_when_no_embed_summary(isolated_env):
    """record_message returns None and does not buffer messages with empty content and no embed_summary."""
    ch_id = "1542081375287640084"
    res1 = ch.record_message(ch_id, "zero-chat", "Zero", True, "", msg_id=111)
    res2 = ch.record_message(ch_id, "zero-chat", "Zero", True, "   ", msg_id=112)
    res3 = ch.record_message(ch_id, "zero-chat", "Zero", True, "", msg_id=113, embed_summary="   ")

    assert res1 is None
    assert res2 is None
    assert res3 is None
    assert len(ch.get_recent_messages(ch_id)) == 0


def test_record_message_uses_embed_summary_when_content_blank(isolated_env):
    """record_message uses embed_summary as effective_content when content is blank."""
    ch_id = "1542081375287640084"
    res = ch.record_message(
        channel_id=ch_id,
        channel_name="zero-chat",
        author_name="Zero",
        is_bot=True,
        content="",
        msg_id=222,
        embed_summary="🛡️ **Card Title**\nApprove Action: Run command",
    )
    assert res is not None
    assert res["id"] == 222
    assert res["content"] == "🛡️ **Card Title**\nApprove Action: Run command"

    msgs = ch.get_recent_messages(ch_id)
    assert len(msgs) == 1
    assert msgs[0]["content"] == "🛡️ **Card Title**\nApprove Action: Run command"


def test_record_message_backfills_blank_existing_entry(isolated_env):
    """If an existing entry with matching msg_id had blank content, a subsequent call backfills it."""
    ch_id = "1542081375287640084"
    ch_key = str(ch_id)
    ch._history_store[ch_key] = deque(
        [
            {
                "id": 333,
                "channel_id": ch_key,
                "channel_name": "zero-chat",
                "author": "Zero",
                "is_bot": True,
                "content": "",
                "timestamp": "2026-11-20 18:00:00 UTC",
                "reactions": {},
            }
        ]
    )

    # Re-recording with msg_id=333 and embed_summary backfills the blank content
    updated = ch.record_message(
        channel_id=ch_id,
        channel_name="zero-chat",
        author_name="Zero",
        is_bot=True,
        content="",
        msg_id=333,
        embed_summary="🛡️ **Backfilled Card**\nAction summary",
    )
    assert updated is not None
    assert updated["id"] == 333
    assert updated["content"] == "🛡️ **Backfilled Card**\nAction summary"
    assert ch._history_store[ch_key][0]["content"] == "🛡️ **Backfilled Card**\nAction summary"


# ---------------------------------------------------------------------------
# 5. Inert outbox.py shell Decision Card validation tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "inert_cmd",
    [
        "python3 /workspace/tools/outbox.py --channel lounge --message 'Status update'",
        "python3 tools/outbox.py --flush",
        "python3 -m tools.outbox --channel zero-chat --message 'Hi'",
        "outbox.py --flush",
        "cd /workspace && python3 tools/outbox.py --channel zero-chat --message 'Update'",
        'python3 tools/outbox.py --channel zero-chat --message "hello && python3 tools/real.py; echo ok | cat"',
        "cd /workspace && python3 tools/outbox.py --channel lounge --message 'Hi' && python3 tools/outbox.py --flush",
        "export FOO=1; echo 'notifying' && sleep 1 && python3 tools/outbox.py --flush || true",
        "bash -c 'cd /workspace && python3 tools/outbox.py --flush'",
    ],
)
def test_validate_decision_shell_payload_rejects_inert_outbox_commands(inert_cmd):
    """Shell Decision Cards that only invoke outbox.py (even with trivial setup or quotes) must be rejected."""
    ok, err = forge_mod._validate_decision_shell_payload("shell", {"command": inert_cmd})
    assert ok is False
    assert "outbox.py" in err
    assert "forge_enqueue" in err


@pytest.mark.parametrize(
    "valid_cmd",
    [
        "python3 tools/real_script.py && python3 tools/outbox.py --channel zero-chat --message 'Done'",
        "python3 tools/outbox.py --channel zero-chat --message 'Starting' && python3 tools/deploy.py --apply",
        "python3 tools/real_script.py --note outbox.py",
    ],
)
def test_validate_decision_shell_payload_allows_real_command_chained_with_outbox(valid_cmd):
    """Genuine chained commands combining a real action with outbox.py must remain allowed."""
    ok, err = forge_mod._validate_decision_shell_payload("shell", {"command": valid_cmd})
    assert ok is True
    assert err == ""


def test_stage_decision_rejects_inert_outbox_shell_card(isolated_env):
    """stage_decision must reject shell Decision Cards whose only action is outbox.py."""
    with pytest.raises(ValueError, match="outbox\\.py"):
        forge_mod.stage_decision(
            category="ops",
            title="Notify Lounge",
            summary="Send an outbox ping.",
            handler_type="shell",
            payload={"command": "cd /workspace && python3 tools/outbox.py --channel lounge --message 'Hello' --flush"},
            db_path=isolated_env["db_path"],
            post_to_discord=False,
        )


# ---------------------------------------------------------------------------
# 6. Human-readable shell Decision Card receipts & atomic channel_history
# ---------------------------------------------------------------------------


def test_shell_decision_card_success_clean_output_has_no_exit_zero(isolated_env):
    """Successful shell Decision Card returns clean human-readable output without 'Exit 0'."""
    db_path = isolated_env["db_path"]
    staged = forge_mod.stage_decision(
        category="ops",
        title="Sync Config",
        summary="Run config sync script.",
        handler_type="shell",
        payload={"command": "printf 'Step 1 complete\\nSynced 4 config files\\n'"},
        db_path=db_path,
        post_to_discord=False,
    )
    res = forge_mod.execute_approval_card(staged["decision_id"], db_path=db_path)

    assert res["ok"] is True
    assert res["status"] == "approved"
    assert res["receipt"] == "Synced 4 config files"
    assert "Exit 0" not in res["receipt"]
    assert "**Result:** Synced 4 config files" in res["formatted_card"]


def test_shell_decision_card_success_skips_channel_history_warning(isolated_env):
    """Shell Decision Card success skips leading [ChannelHistory] Warning and log lines."""
    db_path = isolated_env["db_path"]
    cmd = (
        "printf '[ChannelHistory] Warning: Could not load history from /tmp/ch.json: Expecting value\\n"
        "DEBUG: initializing client\\n"
        "INFO: uploading payload\\n"
        "Dispatched digest to #zero-ops\\n'"
    )
    staged = forge_mod.stage_decision(
        category="ops",
        title="Dispatch Digest",
        summary="Send digest message.",
        handler_type="shell",
        payload={"command": cmd},
        db_path=db_path,
        post_to_discord=False,
    )
    res = forge_mod.execute_approval_card(staged["decision_id"], db_path=db_path)

    assert res["ok"] is True
    assert res["receipt"] == "Dispatched digest to #zero-ops"
    assert "ChannelHistory" not in res["receipt"]


def test_shell_decision_card_success_empty_output(isolated_env):
    """Shell Decision Card success with empty output returns 'Completed successfully.'."""
    db_path = isolated_env["db_path"]
    staged = forge_mod.stage_decision(
        category="ops",
        title="Silent Touch",
        summary="Run silent command.",
        handler_type="shell",
        payload={"command": "true"},
        db_path=db_path,
        post_to_discord=False,
    )
    res = forge_mod.execute_approval_card(staged["decision_id"], db_path=db_path)

    assert res["ok"] is True
    assert res["receipt"] == "Completed successfully."


def test_shell_decision_card_success_custom_receipt_and_truncation():
    """_format_shell_decision_receipt honors non-empty success_receipt and truncates long lines to <=240 chars."""
    assert (
        forge_mod._format_shell_decision_receipt(
            0,
            "noisy stdout",
            "",
            payload={"success_receipt": "  Restarted media stack cleanly.  "},
        )
        == "Restarted media stack cleanly."
    )
    # Blank/non-str success_receipt falls back to stdout
    assert (
        forge_mod._format_shell_decision_receipt(
            0,
            "Actual output line",
            "",
            payload={"success_receipt": "   "},
        )
        == "Actual output line"
    )
    long_line = "x" * 300
    truncated = forge_mod._format_shell_decision_receipt(0, long_line, None)
    assert len(truncated) <= 240
    assert truncated.endswith("...")


def test_shell_decision_card_failure_receipt(isolated_env):
    """Failed shell Decision Card returns 'Failed (exit N): ...' and filters warning noise."""
    db_path = isolated_env["db_path"]
    staged = forge_mod.stage_decision(
        category="ops",
        title="Failing Job",
        summary="Run command that exits 2.",
        handler_type="shell",
        payload={"command": "echo '[ChannelHistory] Warning: transient' >&2; echo 'Permission denied' >&2; exit 2"},
        db_path=db_path,
        post_to_discord=False,
    )
    res = forge_mod.execute_approval_card(staged["decision_id"], db_path=db_path)

    assert res["ok"] is False
    assert res["status"] == "failed"
    assert res["receipt"] == "Failed (exit 2): Permission denied"

    # When stderr only has warning noise, prefer non-warning line from stdout
    receipt_from_stdout = forge_mod._format_shell_decision_receipt(
        3,
        "Fatal: missing token",
        "[ChannelHistory] Warning: corrupt cache",
    )
    assert receipt_from_stdout == "Failed (exit 3): Fatal: missing token"

    # Empty stderr and stdout
    assert forge_mod._format_shell_decision_receipt(1, None, "") == "Failed (exit 1)."


def test_channel_history_concurrent_atomic_save_history(isolated_env):
    """Concurrent save_history(force=True) calls produce valid JSON without leftover .tmp files."""
    hist_file = isolated_env["hist_file"]
    ch._history_store["1542081375287640084"] = deque(
        [{"id": i, "author": "Zero", "content": f"msg-{i}"} for i in range(10)],
        maxlen=ch.MAX_HISTORY_PER_CHANNEL,
    )

    errors: list[Exception] = []
    barrier = threading.Barrier(8)

    def _worker():
        try:
            barrier.wait(timeout=5)
            for _ in range(5):
                ch.save_history(force=True)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert hist_file.exists()
    loaded = json.loads(hist_file.read_text(encoding="utf-8"))
    assert "1542081375287640084" in loaded
    assert len(loaded["1542081375287640084"]) == 10
    leftover_tmps = list(hist_file.parent.glob("*.tmp"))
    assert leftover_tmps == []


def test_channel_history_warnings_route_to_stderr(isolated_env, tmp_path, monkeypatch, capsys):
    """Corrupt history/watermark load warnings go to stderr while stdout stays clean."""
    hist_file = isolated_env["hist_file"]
    hist_file.write_text("{corrupt json", encoding="utf-8")

    wm_file = tmp_path / "test_watermarks.json"
    wm_file.write_text("{corrupt watermarks", encoding="utf-8")
    monkeypatch.setattr(ch, "CHANNEL_WATERMARKS_FILE", wm_file)

    ch.load_history()
    ch.load_watermarks()
    captured = capsys.readouterr()

    assert captured.out == ""
    assert "[ChannelHistory] Warning: Could not load history" in captured.err
    assert "[ChannelHistory] Warning: Could not load watermarks" in captured.err

    # Also verify save_watermarks writes atomically with no leftover .tmp files
    ch._seen_watermarks["1542081375287640084"] = 999
    ch.save_watermarks()
    assert json.loads(wm_file.read_text(encoding="utf-8")) == {"1542081375287640084": 999}
    assert list(wm_file.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 7. Multi-agent auto-reload detection & per-agent Decision Card staging
# ---------------------------------------------------------------------------


def test_detect_reload_target_agents_modules_and_exclusions():
    """Verify _detect_reload_target_agents resolves Zero, Vulcan, and Ivy cleanly and skips non-live/test files."""
    # Zero-only modules
    for mod in (
        "tools/bridge_voice.py",
        "tools/bridge_pulse.py",
        "tools/bridge_watchdog.py",
        "tools/memory_recall.py",
        "tools/classifier.py",
        "tools/bridge_ambient.py",
    ):
        assert forge_mod._detect_reload_target_agents("/workspace", [mod]) == ["zero"]

    # Shared Zero + Vulcan + Ivy bridge*.py modules (excluding Zero-only modules)
    for mod in (
        "tools/bridge.py",
        "tools\\bridge_checklist.py",
        "tools/bridge_commands.py",
        "tools/bridge_handlers.py",
        "tools/bridge_scheduler.py",
        "tools/bridge_state.py",
    ):
        assert forge_mod._detect_reload_target_agents("/workspace", [mod]) == ["zero", "vulcan", "ivy"]

    # Shared Zero + Vulcan exact live modules (e.g. forge.py stays zero + vulcan)
    for mod in (
        "tools/channel_history.py",
        "tools/outbox.py",
        "tools/forge.py",
    ):
        assert forge_mod._detect_reload_target_agents("/workspace", [mod]) == ["zero", "vulcan"]

    # Zero/Vulcan repo aliases
    assert forge_mod._detect_reload_target_agents("zero-agent", ["tools/outbox.py"]) == ["zero", "vulcan"]
    assert forge_mod._detect_reload_target_agents("zero-agent", ["tools/bridge_state.py"]) == ["zero", "vulcan", "ivy"]
    assert forge_mod._detect_reload_target_agents("discord-agy-agent", ["classifier.py"]) == ["zero"]

    # Ivy repo or repos/ivy-agent/ subpath
    for mod in ("ivy_daemon.py", "bridge.py", "channel_history.py", "outbox.py", "memory_recall.py", "forge.py"):
        assert forge_mod._detect_reload_target_agents("/workspace/repos/ivy-agent", [mod]) == ["ivy"]
        assert forge_mod._detect_reload_target_agents("discord-ivy-agent", [mod]) == ["ivy"]
    assert forge_mod._detect_reload_target_agents(
        "/workspace", ["repos\\ivy-agent\\ivy_daemon.py"]
    ) == ["ivy"]

    # Combined multi-agent build returns deduplicated canonical order ['zero', 'vulcan', 'ivy']
    assert forge_mod._detect_reload_target_agents(
        "/workspace",
        ["repos/ivy-agent/ivy_daemon.py", "tools/forge.py", "tools/bridge_voice.py"],
    ) == ["zero", "vulcan", "ivy"]

    # Non-.py, test files, unrelated scripts, and unrelated repos are skipped
    assert forge_mod._detect_reload_target_agents(
        "/workspace",
        [
            "tools/bridge.md",
            "tools/test_bridge_checklist.py",
            "tools/forge_test.py",
            "tools/deploy_hearth.py",
        ],
    ) == []
    assert forge_mod._detect_reload_target_agents("/workspace/repos/mirrormere", ["outbox.py"]) == []

    # Explicit fallback when no live files matched
    assert forge_mod._detect_reload_target_agents(
        "/workspace", ["docs/README.md"], explicit_touches_core_bridge=True, origin_channel_id=forge_mod.FORGE_CHANNEL_ID
    ) == ["vulcan"]
    assert forge_mod._detect_reload_target_agents(
        "/workspace", ["docs/README.md"], explicit_touches_core_bridge=True, origin_channel_id=forge_mod.BASEBALL_CHANNEL_ID
    ) == ["ivy"]
    assert forge_mod._detect_reload_target_agents(
        "/workspace", ["docs/README.md"], explicit_touches_core_bridge=True, origin_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID
    ) == ["zero"]


def test_detect_touches_core_bridge_ignores_false_override_and_honors_skip_auto_reload():
    """Explicit touches_core_bridge=False must not hide live runtime targets; skip_auto_reload=True disables it."""
    for tf in (
        "tools/bridge_checklist.py",
        "tools/channel_history.py",
        "tools/outbox.py",
        "tools/forge.py",
        "repos/ivy-agent/ivy_daemon.py",
    ):
        plan = {
            "repo": "/workspace",
            "touches_core_bridge": False,
            "chunks": [{"title": "c0", "target_files": [tf]}],
        }
        assert forge_mod._detect_touches_core_bridge(plan) is True

    # skip_auto_reload suppresses even when live bridge files & explicit True are set
    skipped_plan = {
        "repo": "/workspace",
        "touches_core_bridge": True,
        "skip_auto_reload": True,
        "chunks": [{"title": "c0", "target_files": ["tools/bridge.py"]}],
    }
    assert forge_mod._detect_touches_core_bridge(skipped_plan) is False

    # Test-only / doc-only plans with touches_core_bridge=False return False
    test_only_plan = {
        "repo": "/workspace",
        "touches_core_bridge": False,
        "chunks": [{"title": "c0", "target_files": ["tools/test_bridge_checklist.py", "docs/README.md"]}],
    }
    assert forge_mod._detect_touches_core_bridge(test_only_plan) is False


def test_dispatch_build_completion_queues_auto_reload_by_default(isolated_env, tmp_path, monkeypatch):
    """By default (auto_reload_on_bridge_merge=True), build completion queues idle-gated reload without Decision Cards."""
    import tools.bridge_state as bridge_state

    db_path = isolated_env["db_path"]
    fake_data_dir = tmp_path / "data"
    fake_data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(forge_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(bridge_state, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr("tools.bridge_state.get_runtime_rules", lambda: {})

    build_id = "fg-auto-reload-1"
    sibling_id = "fg-auto-reload-sibling"
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, '/workspace', 3, 0, ?, NULL, '{}', 'completed', 1000, 1000)
            """,
            (build_id, "Unified Bridge Update", "Unified Bridge Update", forge_mod.ZERO_OPS_CHANNEL_ID),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES (?, ?, 0, 'Chunk 0', ?, 'Update bridge handlers', 'merged')
            """,
            (f"{build_id}-c0", build_id, json.dumps(["tools/bridge_handlers.py"])),
        )
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status,
                created_at, updated_at
            ) VALUES (?, 'Queued Sibling', 'Queued Sibling', '/workspace', 2, 0, ?, NULL, '{}', 'queued', 1001, 1001)
            """,
            (sibling_id, forge_mod.ZERO_OPS_CHANNEL_ID),
        )

    post_pending_calls: list[dict] = []
    outbox_calls: list[dict] = []
    monkeypatch.setattr(forge_mod, "post_pending_decision_cards", lambda **kw: post_pending_calls.append(kw) or [])
    monkeypatch.setattr("tools.outbox.queue_outbox_message", lambda **kw: outbox_calls.append(kw) or {"ok": True})

    assert forge_mod.dispatch_build_completion_to_origin(build_id, db_path=db_path) is True
    assert post_pending_calls == []

    with forge_mod.get_db_connection(db_path) as conn:
        decision_rows = conn.execute("SELECT * FROM forge_decisions WHERE category = 'bridge_reload'").fetchall()
    assert decision_rows == []

    ledger_path = fake_data_dir / "bridge_reload_requests.json"
    assert ledger_path.exists()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert set(ledger["agents"].keys()) == {"zero", "vulcan", "ivy"}
    assert ledger["agents"]["zero"]["build_id"] == build_id
    assert ledger["agents"]["ivy"]["initiator"] == "forge"

    envelope = outbox_calls[0]["content"]
    assert "Idle-gated automatic in-place reload has been queued for Zero, Vulcan, Ivy" in envelope
    assert "no approval needed" in envelope
    assert "idle-gating will automatically defer the reload" in envelope


def test_dispatch_build_completion_stages_per_agent_reload_cards(isolated_env, monkeypatch):
    """When auto_reload_on_bridge_merge=False, dispatch_build_completion_to_origin stages one card per agent."""
    db_path = isolated_env["db_path"]
    build_id = "fg-multi-reload-1"
    monkeypatch.setattr("tools.bridge_state.get_runtime_rules", lambda: {"auto_reload_on_bridge_merge": False})

    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status,
                created_at, updated_at
            ) VALUES (?, ?, ?, '/workspace', 3, 0, ?, NULL, '{}', 'completed', 1000, 1000)
            """,
            (build_id, "Upgrade Checklist & Ivy Sync", "Upgrade Checklist & Ivy Sync", forge_mod.ZERO_OPS_CHANNEL_ID),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES (?, ?, 0, 'Chunk 0', ?, 'Update checklist', 'merged')
            """,
            (f"{build_id}-c0", build_id, json.dumps(["tools/bridge_checklist.py", "tools/channel_history.py"])),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES (?, ?, 1, 'Chunk 1', ?, 'Update ivy daemon', 'merged')
            """,
            (f"{build_id}-c1", build_id, json.dumps(["repos/ivy-agent/ivy_daemon.py"])),
        )

    post_pending_calls: list[dict] = []
    outbox_calls: list[dict] = []
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda *a, **kw: "fake-token")
    monkeypatch.setattr(forge_mod, "_post_decision_card_rest", lambda *a, **kw: None)
    monkeypatch.setattr(
        forge_mod,
        "post_pending_decision_cards",
        lambda **kw: post_pending_calls.append(kw) or [],
    )
    monkeypatch.setattr("tools.outbox.queue_outbox_message", lambda **kw: outbox_calls.append(kw) or {"ok": True})

    assert forge_mod.dispatch_build_completion_to_origin(build_id, db_path=db_path) is True
    assert len(post_pending_calls) == 1
    assert post_pending_calls[0]["channel_id"] == forge_mod.ZERO_OPS_CHANNEL_ID

    with forge_mod.get_db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM forge_decisions WHERE category = 'bridge_reload' ORDER BY created_at ASC"
        ).fetchall()

    assert len(rows) == 3
    by_agent = {json.loads(r["payload_json"])["target_agent"]: r for r in rows}
    assert set(by_agent.keys()) == {"zero", "vulcan", "ivy"}
    assert by_agent["zero"]["title"] == "Reload Zero Bridge: Upgrade Checklist & Ivy Sync"
    assert by_agent["vulcan"]["title"] == "Reload Vulcan Bridge: Upgrade Checklist & Ivy Sync"
    assert by_agent["ivy"]["title"] == "Reload Ivy Bridge: Upgrade Checklist & Ivy Sync"
    assert "**Approve Action:** Reloads the Zero Discord bridge" in by_agent["zero"]["summary"]
    assert "**Approve Action:** Reloads the Vulcan FORGE bridge" in by_agent["vulcan"]["summary"]
    assert "**Approve Action:** Reloads the Ivy Discord bridge in-place" in by_agent["ivy"]["summary"]

    envelope = outbox_calls[0]["content"]
    assert "Zero, Vulcan, Ivy (3 cards)" in envelope


def test_dispatch_build_completion_skip_auto_reload_and_baseball_defer(isolated_env, tmp_path, monkeypatch):
    """skip_auto_reload suppresses both auto-reload and reload cards; #baseball defers card posting when disabled."""
    import tools.bridge_state as bridge_state

    db_path = isolated_env["db_path"]
    fake_data_dir = tmp_path / "data"
    fake_data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(forge_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(bridge_state, "DATA_DIR", fake_data_dir)

    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status,
                created_at, updated_at
            ) VALUES ('fg-skip-reload', 'Skip Reload Build', 'Skip Reload Build', '/workspace', 2, 1, ?, NULL, ?, 'completed', 1000, 1000)
            """,
            (forge_mod.ZERO_OPS_CHANNEL_ID, json.dumps({"skip_auto_reload": True})),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES ('fg-skip-reload-c0', 'fg-skip-reload', 0, 'Chunk 0', '["tools/bridge.py"]', 'Do work', 'merged')
            """
        )

        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, origin_thread_id, plan_json, status,
                created_at, updated_at
            ) VALUES ('fg-ivy-defer', 'Ivy Core Sync', 'Ivy Core Sync', '/workspace/repos/ivy-agent', 2, 0, ?, NULL, '{}', 'completed', 1000, 1000)
            """,
            (forge_mod.BASEBALL_CHANNEL_ID,),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json,
                instructions, status
            ) VALUES ('fg-ivy-defer-c0', 'fg-ivy-defer', 0, 'Chunk 0', '["ivy_daemon.py"]', 'Update ivy', 'merged')
            """
        )

    rest_calls: list[tuple] = []
    pending_calls: list[dict] = []
    outbox_calls: list[dict] = []
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda *a, **kw: None)
    monkeypatch.setattr(forge_mod, "_post_decision_card_rest", lambda *a, **kw: rest_calls.append((a, kw)))
    monkeypatch.setattr(forge_mod, "post_pending_decision_cards", lambda **kw: pending_calls.append(kw) or [])
    monkeypatch.setattr("tools.outbox.queue_outbox_message", lambda **kw: outbox_calls.append(kw) or {"ok": True})

    monkeypatch.setattr("tools.bridge_state.get_runtime_rules", lambda: {"auto_reload_on_bridge_merge": True})
    assert forge_mod.dispatch_build_completion_to_origin("fg-skip-reload", db_path=db_path) is True
    assert "bridge_reload" not in outbox_calls[0]["content"]
    assert "auto-reload" not in outbox_calls[0]["content"].lower()
    assert not (fake_data_dir / "bridge_reload_requests.json").exists()

    monkeypatch.setattr("tools.bridge_state.get_runtime_rules", lambda: {"auto_reload_on_bridge_merge": False})
    assert forge_mod.dispatch_build_completion_to_origin("fg-ivy-defer", db_path=db_path) is True
    assert rest_calls == []
    assert pending_calls == []
    assert "for Ivy" in outbox_calls[1]["content"]

    with forge_mod.get_db_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM forge_decisions WHERE category = 'bridge_reload'").fetchall()

    assert len(rows) == 1
    assert rows[0]["title"] == "Reload Ivy Bridge: Ivy Core Sync"
    assert json.loads(rows[0]["payload_json"]) == {
        "build_id": "fg-ivy-defer",
        "reason": "FORGE build fg-ivy-defer (Ivy Core Sync)",
        "target_agent": "ivy",
    }


# ---------------------------------------------------------------------------
# 8. Multi-agent bridge_reload execution & non-self reload guard
# ---------------------------------------------------------------------------


def test_ensure_decision_action_clarity_bridge_reload_agent_specific():
    """_ensure_decision_action_clarity emits agent-specific Approve Action text for bridge_reload."""
    zero_default = forge_mod._ensure_decision_action_clarity("Reload needed.", "bridge_reload", {})
    zero_explicit = forge_mod._ensure_decision_action_clarity(
        "Reload needed.", "bridge_reload", {"target_agent": "zero"}
    )
    vulcan_text = forge_mod._ensure_decision_action_clarity(
        "Reload needed.", "bridge_reload", {"target_agent": "vulcan"}
    )
    ivy_inplace_text = forge_mod._ensure_decision_action_clarity(
        "Reload needed.", "bridge_reload", {"target_agent": "ivy"}
    )
    ivy_container_text = forge_mod._ensure_decision_action_clarity(
        "Reload needed.", "bridge_reload", {"target_agent": "ivy", "restart_container": True}
    )
    all_text = forge_mod._ensure_decision_action_clarity(
        "Reload needed.", "bridge_reload", {"target_agent": "all"}
    )

    assert "**Approve Action:** Trigger Zero in-place bridge reload" in zero_default
    assert "**Approve Action:** Trigger Zero in-place bridge reload" in zero_explicit
    assert "**Approve Action:** Trigger Vulcan in-place bridge reload" in vulcan_text
    assert "**Approve Action:** Trigger Ivy in-place bridge reload" in ivy_inplace_text
    assert "**Approve Action:** Restart Ivy Discord bridge via Host 2 Docker Compose" in ivy_container_text
    assert "**Approve Action:** Trigger idle-gated in-place reload for Zero, Vulcan, and Ivy" in all_text
    assert forge_mod._resolve_reload_decision_agent({"payload": {"target_agent": "all"}}) == "all"


def test_execute_approval_card_bridge_reload_zero_and_vulcan_flags(isolated_env, tmp_path, monkeypatch):
    """execute_approval_card writes agent-specific reload flags and returns target_agent for zero and vulcan."""
    db_path = isolated_env["db_path"]
    fake_data_dir = tmp_path / "data"
    fake_data_dir.mkdir(parents=True, exist_ok=True)
    ws_data_dir = tmp_path / "ws_data"
    ws_data_dir.mkdir(parents=True, exist_ok=True)

    real_path = Path

    def _safe_path(arg, *args):
        p = real_path(arg, *args)
        if str(p) in ("/workspace/data", "/workspace/data/reload_bridge.flag", "/workspace/data/reload_vulcan.flag"):
            return ws_data_dir if str(p) == "/workspace/data" else ws_data_dir / p.name
        return p

    monkeypatch.setattr(forge_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(forge_mod, "Path", _safe_path)
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: False)

    z_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Zero Bridge",
        summary="Reload Zero.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-z-exec", "target_agent": "zero"},
        channel_id=forge_mod.ZERO_OPS_CHANNEL_ID,
        db_path=db_path,
    )
    z_res = forge_mod.execute_approval_card(z_card["decision_id"], db_path=db_path)

    assert z_res["ok"] is True
    assert z_res["target_agent"] == "zero"
    assert z_res["receipt"] == "Triggered Zero in-place bridge reload"
    assert (fake_data_dir / "reload_bridge.flag").exists()
    assert (ws_data_dir / "reload_bridge.flag").exists()
    assert not (fake_data_dir / "reload_vulcan.flag").exists()
    assert not (ws_data_dir / "reload_vulcan.flag").exists()

    v_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Vulcan Bridge",
        summary="Reload Vulcan.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-v-exec", "target_agent": "vulcan"},
        channel_id=forge_mod.FORGE_CHANNEL_ID,
        db_path=db_path,
    )
    v_res = forge_mod.execute_approval_card(v_card["decision_id"], db_path=db_path)

    assert v_res["ok"] is True
    assert v_res["target_agent"] == "vulcan"
    assert v_res["receipt"] == "Triggered Vulcan in-place bridge reload (applies within 15s)"
    assert (fake_data_dir / "reload_vulcan.flag").exists()
    assert (ws_data_dir / "reload_vulcan.flag").exists()


def test_execute_approval_card_bridge_reload_ivy_ssh(isolated_env, monkeypatch):
    """execute_approval_card restarts Ivy on Host 2 via nas_config.run_ssh and restores FORGE_APPROVED_CARD_EXECUTION."""
    import os
    import tools.nas_config as nas_config

    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: False)
    monkeypatch.setattr(nas_config, "HOST_2_IP", "198.51.100.84")
    monkeypatch.setattr(nas_config, "HOST_2_DOCKER_ROOT", "/srv/docker-nvme")
    monkeypatch.setattr(nas_config, "DOCKER_ROOT", "/srv/docker")
    monkeypatch.delenv("IVY_COMPOSE_DIR", raising=False)
    monkeypatch.delenv("IVY_COMPOSE_FILE", raising=False)
    monkeypatch.delenv("IVY_COMPOSE_SERVICE", raising=False)
    monkeypatch.delenv("FORGE_APPROVED_CARD_EXECUTION", raising=False)

    ssh_calls: list[tuple] = []

    def _fake_run_ssh(host, remote_cmd, timeout=120, **kwargs):
        ssh_calls.append((host, remote_cmd, timeout, os.environ.get("FORGE_APPROVED_CARD_EXECUTION")))
        return 0, "restarted", ""

    monkeypatch.setattr(nas_config, "run_ssh", _fake_run_ssh)

    ivy_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Ivy Bridge",
        summary="Restart Ivy.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-i-exec", "target_agent": "ivy", "restart_container": True},
        channel_id=forge_mod.BASEBALL_CHANNEL_ID,
        db_path=db_path,
    )
    res = forge_mod.execute_approval_card(ivy_card["decision_id"], db_path=db_path)

    assert res["ok"] is True
    assert res["target_agent"] == "ivy"
    assert res["receipt"] == "Restarted Ivy bridge cleanly via Host 2 Docker Compose"
    assert "FORGE_APPROVED_CARD_EXECUTION" not in os.environ
    assert len(ssh_calls) == 1
    host, cmd, timeout, approved_env = ssh_calls[0]
    assert host == "198.51.100.84"
    assert timeout == 60
    assert approved_env == "1"
    assert "cd /srv/docker-nvme/discord-ivy-agent" in cmd
    assert "docker compose -f /srv/docker-nvme/discord-ivy-agent/docker-compose.yml restart ivy-baseball-agent" in cmd

    # Verify non-zero exit returns failed status with concise stderr and restores prior env value
    monkeypatch.setenv("FORGE_APPROVED_CARD_EXECUTION", "0")
    monkeypatch.setattr(
        nas_config,
        "run_ssh",
        lambda host, remote_cmd, timeout=120, **kwargs: (1, "", "no such service: ivy-baseball-agent"),
    )
    fail_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Ivy Bridge Fail",
        summary="Restart Ivy fail.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-i-fail", "target_agent": "ivy", "restart_container": True},
        channel_id=forge_mod.BASEBALL_CHANNEL_ID,
        db_path=db_path,
    )
    fail_res = forge_mod.execute_approval_card(fail_card["decision_id"], db_path=db_path)

    assert fail_res["ok"] is False
    assert fail_res["status"] == "failed"
    assert fail_res["target_agent"] == "ivy"
    assert "exit 1" in fail_res["receipt"]
    assert "no such service" in fail_res["receipt"]
    assert os.environ.get("FORGE_APPROVED_CARD_EXECUTION") == "0"


def test_execute_decision_bridge_reload_all_and_ivy_inplace(isolated_env, tmp_path, monkeypatch):
    """execute_decision handles target_agent='ivy' in-place and target_agent='all' via reload ledger."""
    import tools.bridge_state as bridge_state
    import tools.nas_config as nas_config

    db_path = isolated_env["db_path"]
    fake_data_dir = tmp_path / "data"
    fake_data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(forge_mod, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(bridge_state, "DATA_DIR", fake_data_dir)
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: False)

    ssh_calls: list[tuple] = []
    monkeypatch.setattr(nas_config, "run_ssh", lambda *a, **kw: ssh_calls.append(a) or (0, "", ""))

    ivy_inplace_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Ivy In-Place",
        summary="Reload Ivy in-place.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-i-inplace", "target_agent": "ivy"},
        channel_id=forge_mod.BASEBALL_CHANNEL_ID,
        db_path=db_path,
    )
    ivy_res = forge_mod.execute_decision(ivy_inplace_card["decision_id"], db_path=db_path)
    assert ivy_res["ok"] is True
    assert ivy_res["target_agent"] == "ivy"
    assert "in-place" in ivy_res["receipt"].lower()
    assert ssh_calls == []

    ledger = json.loads((fake_data_dir / "bridge_reload_requests.json").read_text(encoding="utf-8"))
    assert list(ledger["agents"].keys()) == ["ivy"]
    assert ledger["agents"]["ivy"]["build_id"] == "fg-i-inplace"

    # Stage a pending Zero card to verify target_agent='all' auto-clears pending reload cards across agents
    pending_zero = forge_mod.stage_decision(
        category="bridge_reload",
        title="Stale Zero Card",
        summary="Reload Zero.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-z-stale", "target_agent": "zero"},
        channel_id=forge_mod.ZERO_OPS_CHANNEL_ID,
        db_path=db_path,
    )
    all_card = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload All Bridges",
        summary="Reload Zero, Vulcan, and Ivy.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-all-exec", "target_agent": "all"},
        channel_id=forge_mod.ZERO_OPS_CHANNEL_ID,
        db_path=db_path,
    )
    all_res = forge_mod.execute_decision(all_card["decision_id"], db_path=db_path)
    assert all_res["ok"] is True
    assert all_res["target_agent"] == "all"
    assert "Zero, Vulcan, and Ivy" in all_res["receipt"]
    assert ssh_calls == []

    ledger_after = json.loads((fake_data_dir / "bridge_reload_requests.json").read_text(encoding="utf-8"))
    assert set(ledger_after["agents"].keys()) == {"zero", "vulcan", "ivy"}
    assert ledger_after["agents"]["zero"]["build_id"] == "fg-all-exec"
    assert ledger_after["agents"]["vulcan"]["build_id"] == "fg-all-exec"
    assert ledger_after["agents"]["ivy"]["build_id"] == "fg-all-exec"

    with forge_mod.get_db_connection(db_path) as conn:
        stale_row = conn.execute(
            "SELECT status FROM forge_decisions WHERE id = ?",
            (pending_zero["decision_id"],),
        ).fetchone()
    assert stale_row["status"] == "dismissed"


def test_slash_reload_all_and_autocomplete(tmp_path, monkeypatch):
    """/reload all queues all three agents, marks invoking agent applied before reload, and handles RO DATA_DIR."""
    import asyncio
    from unittest.mock import AsyncMock
    import tools.bridge as bridge
    import tools.bridge_commands as bc
    import tools.bridge_state as bridge_state

    async def _run():
        choices = await bridge.slash_reload_autocomplete(MagicMock(), "")
        values = [c.value for c in choices]
        assert values == ["in-place", "all", "container"]
        all_choice = next(c for c in choices if c.value == "all")
        assert "Zero, Vulcan & Ivy" in all_choice.name

        fake_data_dir = tmp_path / "rw_data"
        fake_data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(bridge, "DATA_DIR", fake_data_dir)
        monkeypatch.setattr(bc, "DATA_DIR", fake_data_dir)
        monkeypatch.setattr(bridge_state, "DATA_DIR", fake_data_dir)
        monkeypatch.setattr(bridge, "get_active_agent_role", lambda: "zero")
        monkeypatch.setattr(bc, "get_active_agent_role", lambda: "zero")
        monkeypatch.setattr(bridge, "_check_slash_authorized", lambda inter: (True, ""))
        monkeypatch.delenv("AGENT_NAME", raising=False)

        observed_applied_before_reload: list[bool] = []

        async def _fake_execute_reload(**kwargs):
            pending_self = bc.get_pending_reload_request("zero", boot_time=0.0, data_dir=fake_data_dir)
            observed_applied_before_reload.append(pending_self is None)

        monkeypatch.setattr(bridge, "_execute_reload", _fake_execute_reload)

        interaction = MagicMock()
        interaction.user = MagicMock()
        interaction.user.id = bridge.OWNER_USER_ID
        interaction.user.display_name = "Ryan"
        interaction.channel = MagicMock()
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()

        await bridge.slash_reload.callback(interaction, mode="all")

        assert observed_applied_before_reload == [True]
        sent_msg = interaction.followup.send.call_args.args[0]
        assert "Vulcan, Ivy" in sent_msg
        assert bc.get_pending_reload_request("vulcan", boot_time=0.0, data_dir=fake_data_dir) is not None
        assert bc.get_pending_reload_request("ivy", boot_time=0.0, data_dir=fake_data_dir) is not None

        # Read-only / failing ledger from Ivy must still execute Ivy's own reload cleanly
        monkeypatch.setattr(bridge, "get_active_agent_role", lambda: "ivy")
        monkeypatch.setattr(
            bc,
            "queue_bridge_reload_request",
            MagicMock(side_effect=PermissionError("Read-only file system")),
        )
        ro_reload_mock = AsyncMock()
        monkeypatch.setattr(bridge, "_execute_reload", ro_reload_mock)
        interaction.followup.send.reset_mock()

        await bridge.slash_reload.callback(interaction, mode="all")
        ro_reload_mock.assert_awaited_once()
        ro_msg = interaction.followup.send.call_args.args[0]
        assert "Ivy" in ro_msg

    asyncio.run(_run())


def test_bridge_on_button_interaction_non_self_reload_guard(monkeypatch):
    """Approving a non-self bridge_reload card (e.g. Vulcan/Ivy on Zero) must never clear flags or reload self."""
    import asyncio
    from unittest.mock import AsyncMock
    import discord
    import tools.bridge as bridge

    def _run_click(res_payload: dict, current_agent: str):
        interaction = MagicMock()
        interaction.type = discord.InteractionType.component
        interaction.data = {"custom_id": "forge_approve:dec-reload-test"}
        interaction.user = MagicMock()
        interaction.user.id = bridge.OWNER_USER_ID
        interaction.user.display_name = "Owner"
        interaction.channel = MagicMock()
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        interaction.message = MagicMock()
        interaction.message.embeds = []
        interaction.message.content = "Reload Card"
        interaction.message.edit = AsyncMock()

        mock_conn = MagicMock()
        mock_conn.execute.return_value.fetchone.return_value = None
        mock_ctx = MagicMock()
        mock_ctx.__enter__.return_value = mock_conn
        mock_ctx.__exit__.return_value = False

        clear_mock = MagicMock()
        reload_mock = AsyncMock()
        monkeypatch.setattr(forge_mod, "get_db_connection", lambda *a, **kw: mock_ctx)
        monkeypatch.setattr(forge_mod, "execute_decision", lambda *a, **kw: dict(res_payload))
        monkeypatch.setattr(forge_mod, "_get_current_agent_key", lambda: current_agent)
        monkeypatch.setattr(bridge, "_clear_reload_flags", clear_mock)
        monkeypatch.setattr(bridge, "_execute_reload", reload_mock)

        asyncio.run(bridge.on_button_interaction(interaction))
        return clear_mock, reload_mock

    # 1. Zero handling Vulcan card -> must NOT clear Zero flags or reload Zero
    clear_v, reload_v = _run_click(
        {"ok": True, "handler_type": "bridge_reload", "target_agent": "vulcan", "formatted_card": "Done"},
        current_agent="zero",
    )
    clear_v.assert_not_called()
    reload_v.assert_not_awaited()

    # 2. Zero handling Ivy card -> must NOT clear Zero flags or reload Zero
    clear_i, reload_i = _run_click(
        {"ok": True, "handler_type": "bridge_reload", "target_agent": "ivy", "formatted_card": "Done"},
        current_agent="zero",
    )
    clear_i.assert_not_called()
    reload_i.assert_not_awaited()

    # 3. Zero handling Zero card -> MUST clear flags and reload self
    clear_z, reload_z = _run_click(
        {"ok": True, "handler_type": "bridge_reload", "target_agent": "zero", "formatted_card": "Done"},
        current_agent="zero",
    )
    assert clear_z.call_count == 2
    reload_z.assert_awaited_once()

    # 4. Vulcan handling Vulcan card -> MUST clear flags and reload self
    clear_vv, reload_vv = _run_click(
        {"ok": True, "handler_type": "bridge_reload", "target_agent": "vulcan", "formatted_card": "Done"},
        current_agent="vulcan",
    )
    assert clear_vv.call_count == 2
    reload_vv.assert_awaited_once()


# ---------------------------------------------------------------------------
# 9. JSON shell Decision Card receipts, Vulcan Zero-channel tokens & warning logs
# ---------------------------------------------------------------------------


def test_shell_decision_card_json_error_receipts():
    """_format_shell_decision_receipt extracts real failure details from JSON stdout/stderr instead of '}'."""
    # Nested stderr inside pretty-printed JSON on stdout (e.g. provision_ivy.py PermissionError)
    nested_err_json = json.dumps(
        {
            "ok": False,
            "action": "cutover",
            "returncode": 1,
            "stdout": "",
            "stderr": (
                "Traceback (most recent call last):\n"
                "  File \"<string>\", line 1, in <module>\n"
                "PermissionError: [Errno 13] Permission denied: '/srv/docker-nvme/discord-ivy-agent/docker-compose.yml'"
            ),
            "validation": {"ok": True, "errors": []},
        },
        indent=2,
    )
    res_nested = forge_mod._format_shell_decision_receipt(1, nested_err_json, "")
    assert res_nested.startswith("Failed (exit 1): PermissionError: [Errno 13] Permission denied:")
    assert not res_nested.endswith("}")

    # Priority: top-level error/message/detail/reason > nested stderr > validation.errors > nested stdout
    top_err_json = json.dumps(
        {
            "ok": False,
            "error": "Host 2 preflight failed",
            "stderr": "ignored nested stderr",
            "validation": {"errors": ["ignored validation error"]},
            "stdout": "ignored nested stdout",
        },
        indent=2,
    )
    assert forge_mod._format_shell_decision_receipt(2, top_err_json, "") == "Failed (exit 2): Host 2 preflight failed"

    val_err_json = json.dumps(
        {
            "ok": False,
            "validation": {"ok": False, "errors": ["Missing UNIFIED_SHARED_BRIDGE=1", "Missing /baseball mount"]},
            "stdout": "ignored nested stdout",
        },
        indent=2,
    )
    assert (
        forge_mod._format_shell_decision_receipt(1, val_err_json, "")
        == "Failed (exit 1): Missing UNIFIED_SHARED_BRIDGE=1; Missing /baseball mount"
    )

    nested_stdout_json = json.dumps(
        {
            "ok": False,
            "stderr": "[ChannelHistory] Warning: transient cache miss",
            "stdout": "Step 1\nPREFLIGHT_ABORTED: directory read-only\n",
        },
        indent=2,
    )
    assert (
        forge_mod._format_shell_decision_receipt(1, nested_stdout_json, "")
        == "Failed (exit 1): PREFLIGHT_ABORTED: directory read-only"
    )

    # Trailing multi-line JSON preceded by noisy log lines (including stray '{')
    trailing_json = "INFO: payload {template}\n" + json.dumps({"ok": False, "reason": "Disk quota exceeded"}, indent=2)
    assert forge_mod._format_shell_decision_receipt(1, trailing_json, "") == "Failed (exit 1): Disk quota exceeded"

    # Plain-text fallback skips bare structural punctuation lines ('{', '}', '[', ']', '},', '],')
    malformed_plain = '{\n  "detail_raw": "unclosed\n}\n],\n'
    assert forge_mod._format_shell_decision_receipt(1, malformed_plain, "") == 'Failed (exit 1): "detail_raw": "unclosed'
    assert forge_mod._format_shell_decision_receipt(1, "{\n  }\n[\n]\n", "") == "Failed (exit 1)."


def test_shell_decision_card_json_success_receipts():
    """_format_shell_decision_receipt extracts summary fields or action+ok from JSON stdout on exit 0."""
    # message/summary/receipt/status priority
    msg_json = json.dumps({"ok": True, "message": "Cutover staged and restarted cleanly", "status": "ok"}, indent=2)
    assert forge_mod._format_shell_decision_receipt(0, msg_json, "") == "Cutover staged and restarted cleanly"

    # action + ok fallback (e.g. provision_ivy.py success output)
    action_json = json.dumps({"ok": True, "action": "cutover", "returncode": 0}, indent=2)
    assert forge_mod._format_shell_decision_receipt(0, action_json, "") == "cutover (ok)"

    # custom success_receipt still wins over JSON output
    assert (
        forge_mod._format_shell_decision_receipt(
            0,
            action_json,
            "",
            payload={"success_receipt": "Cut over Ivy cleanly."},
        )
        == "Cut over Ivy cleanly."
    )

    # 240-char truncation still enforced on JSON summaries
    long_json = json.dumps({"summary": "y" * 300}, indent=2)
    truncated = forge_mod._format_shell_decision_receipt(0, long_json, "")
    assert len(truncated) <= 240
    assert truncated.endswith("...")

    # Plain-text success skips structural lines
    assert forge_mod._format_shell_decision_receipt(0, "{\n  }\n", "") == "Completed successfully."


def test_get_discord_token_vulcan_cross_channel_resolves_zero_and_never_leaks_vulcan(tmp_path, monkeypatch):
    """When AGENT_ROLE=vulcan targets #zero-ops, resolve Zero's token sources and never leak Vulcan's token."""
    real_path_cls = Path

    def _fake_path(path_map: dict[str, Path]):
        def _mapper(arg, *args):
            p = real_path_cls(arg, *args)
            key = str(p)
            if key in path_map:
                return path_map[key]
            if key.startswith(("/secrets/", "/opt/zero/", "/docker/", "/app/", "/workspace/.env")):
                return path_map["__missing__"]
            return p

        return _mapper

    missing = tmp_path / "missing"
    vulcan_secrets = tmp_path / "vulcan_env.json"
    vulcan_secrets.write_text(
        json.dumps({"VULCAN_DISCORD_TOKEN": "vulcan-bot-tok", "FORGE_BOT_TOKEN": "forge-bot-tok"}),
        encoding="utf-8",
    )
    app_env = tmp_path / "app.env"
    app_env.write_text("DISCORD_BOT_TOKEN=vulcan-app-tok\n", encoding="utf-8")

    path_map = {
        "/secrets/env.json": vulcan_secrets,
        "/app/.env": app_env,
        "__missing__": missing,
    }

    monkeypatch.setattr(forge_mod, "is_ivy_container", lambda: False)
    monkeypatch.setattr(forge_mod, "Path", _fake_path(path_map))
    monkeypatch.setattr("tools.deliver_image.get_discord_token", lambda: "vulcan-deliver-tok")
    monkeypatch.setenv("AGENT_ROLE", "vulcan")
    monkeypatch.setenv("VULCAN_DISCORD_TOKEN", "vulcan-env-tok")
    monkeypatch.setenv("FORGE_BOT_TOKEN", "forge-env-tok")
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "vulcan-fallback-env-tok")
    monkeypatch.delenv("ZERO_DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("ZERO_BOT_TOKEN", raising=False)

    # 1. No Zero token configured -> must return None (never Vulcan's token)
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) is None
    # Meanwhile #forge still resolves Vulcan's token
    assert forge_mod._get_discord_token(for_forge_channel=True) == "vulcan-env-tok"

    # 2. /opt/zero/.env resolves Zero's token
    zero_dotenv = tmp_path / "zero.env"
    zero_dotenv.write_text("DISCORD_BOT_TOKEN=zero-dotenv-tok\n", encoding="utf-8")
    path_map["/opt/zero/.env"] = zero_dotenv
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "zero-dotenv-tok"

    # 3. Plain-text /opt/zero/secrets/discord_token beats .env and strips whitespace/newlines
    zero_plain = tmp_path / "zero_discord_token"
    zero_plain.write_text("  zero-plain-tok\n", encoding="utf-8")
    path_map["/opt/zero/secrets/discord_token"] = zero_plain
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "zero-plain-tok"

    # 4. /opt/zero/secrets/env.json DISCORD_BOT_TOKEN beats plain-text token
    zero_sec = tmp_path / "zero_sec.json"
    zero_sec.write_text(json.dumps({"DISCORD_BOT_TOKEN": "zero-sec-discord-tok"}), encoding="utf-8")
    path_map["/opt/zero/secrets/env.json"] = zero_sec
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "zero-sec-discord-tok"

    # 5. ZERO_DISCORD_TOKEN in /secrets/env.json beats DISCORD_BOT_TOKEN in env.json
    vulcan_secrets.write_text(
        json.dumps({"VULCAN_DISCORD_TOKEN": "vulcan-bot-tok", "ZERO_DISCORD_TOKEN": "zero-explicit-json-tok"}),
        encoding="utf-8",
    )
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "zero-explicit-json-tok"

    # 6. ZERO_BOT_TOKEN in env takes top precedence
    monkeypatch.setenv("ZERO_BOT_TOKEN", "zero-explicit-env-tok")
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "zero-explicit-env-tok"

    # 7. Inside Zero with VULCAN_DELEGATED=1 (not AGENT_ROLE=vulcan), normal fallback still works
    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.setenv("VULCAN_DELEGATED", "1")
    monkeypatch.delenv("ZERO_BOT_TOKEN", raising=False)
    path_map.clear()
    path_map["__missing__"] = missing
    assert forge_mod._get_discord_token(for_channel_id=forge_mod.ZERO_OPS_CHANNEL_ID) == "vulcan-deliver-tok"


def test_clear_pending_reload_decisions_logs_http_and_missing_token_warnings(isolated_env, monkeypatch, capsys):
    """clear_pending_reload_decisions_for_agent logs warnings on HTTP >= 400, missing token, and patch exceptions."""
    db_path = isolated_env["db_path"]

    c_http = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Zero HTTP Error",
        summary="Reload Zero 1.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-http-err", "target_agent": "zero"},
        channel_id=forge_mod.ZERO_OPS_CHANNEL_ID,
        db_path=db_path,
    )["decision_id"]
    c_notok = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Zero Missing Token",
        summary="Reload Zero 2.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-no-tok", "target_agent": "zero"},
        channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
        db_path=db_path,
    )["decision_id"]
    c_exc = forge_mod.stage_decision(
        category="bridge_reload",
        title="Reload Zero Patch Exception",
        summary="Reload Zero 3.",
        handler_type="bridge_reload",
        payload={"build_id": "fg-exc", "target_agent": "zero"},
        channel_id=forge_mod.ZERO_OPS_CHANNEL_ID,
        db_path=db_path,
    )["decision_id"]

    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_decisions SET message_id = 700001 WHERE id = ?", (c_http,))
        conn.execute("UPDATE forge_decisions SET message_id = 700002 WHERE id = ?", (c_notok,))
        conn.execute("UPDATE forge_decisions SET message_id = 700003 WHERE id = ?", (c_exc,))

    def _fake_token(for_forge_channel=False, for_channel_id=None):
        if for_channel_id == forge_mod.ZERO_CHAT_CHANNEL_ID:
            return None
        return "zero-test-tok"

    def _fake_patch(url, headers=None, json=None, timeout=None):
        if url.endswith("/700003"):
            raise RuntimeError("connection reset")
        resp = MagicMock()
        resp.status_code = 403
        return resp

    monkeypatch.setattr(forge_mod, "_get_discord_token", _fake_token)
    monkeypatch.setattr(forge_mod.requests, "patch", _fake_patch)
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: False)

    cleared = forge_mod.clear_pending_reload_decisions_for_agent(
        agent_name="zero",
        reason="Test warning logs",
        db_path=db_path,
    )
    assert set(cleared) == {c_http, c_notok, c_exc}

    out = capsys.readouterr().out
    assert (
        f"[FORGE] Warning: failed to edit auto-cleared reload card {c_http} "
        f"in channel {forge_mod.ZERO_OPS_CHANNEL_ID} (HTTP 403)"
    ) in out
    assert (
        f"[FORGE] Warning: missing Discord token to edit auto-cleared reload card {c_notok} "
        f"in channel {forge_mod.ZERO_CHAT_CHANNEL_ID}"
    ) in out
    assert (
        f"[FORGE] Warning: exception editing auto-cleared reload card {c_exc} "
        f"in channel {forge_mod.ZERO_OPS_CHANNEL_ID}: connection reset"
    ) in out


# ---------------------------------------------------------------------------
# 10. Spec author resolution, persistence & agent avatar rendering
# ---------------------------------------------------------------------------


def _sample_forge_plan(origin_channel_id: int, **extra) -> dict:
    plan = {
        "title": "Sample Spec Author Build",
        "objective": "Verify spec author attribution.",
        "repo": _REPO_ROOT,
        "origin_channel_id": origin_channel_id,
        "context_fact_sheet": ["Fact 1"],
        "chunks": [
            {
                "title": "Single Chunk",
                "target_files": ["tools/forge.py"],
                "instructions": "Perform a clean scoped update to tools/forge.py.",
            }
        ],
    }
    plan.update(extra)
    return plan


def test_enqueue_build_persists_created_by_for_zero_ivy_vulcan_and_staged_plans(isolated_env, monkeypatch):
    """enqueue_build persists created_by for Zero, Ivy, and Vulcan, and preserves it across approval staging."""
    import tools.bridge_state as bridge_state

    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "post_or_update_build_widget", lambda *a, **kw: None)
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda *a, **kw: False)
    monkeypatch.setattr(forge_mod, "is_ivy_container", lambda: False)
    monkeypatch.delenv("AGENT_ROLE", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bridge_state, "is_vulcan_agent", lambda: False)

    # 1. Explicit agent attribution via _get_current_agent_key / env
    for agent_key, cid in (
        ("zero", forge_mod.ZERO_CHAT_CHANNEL_ID),
        ("ivy", forge_mod.BASEBALL_CHANNEL_ID),
        ("vulcan", forge_mod.FORGE_CHANNEL_ID),
    ):
        monkeypatch.setenv("AGENT_NAME", agent_key)
        res = forge_mod.enqueue_build(
            _sample_forge_plan(cid, title=f"Build by {agent_key}"),
            db_path=db_path,
            post_widget=False,
            allow_overlap=True,
        )
        assert res["ok"] is True
        with forge_mod.get_db_connection(db_path) as conn:
            row = conn.execute("SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = ?", (res["build_id"],)).fetchone()
        assert json.loads(row["plan_json"])["created_by"] == agent_key
        assert forge_mod._resolve_build_spec_author(row) == agent_key

    # 1b. Fallback via origin_channel_id when _get_current_agent_key returns empty/unknown
    with monkeypatch.context() as mp:
        mp.setattr(forge_mod, "_get_current_agent_key", lambda: "")
        res_fb = forge_mod.enqueue_build(
            _sample_forge_plan(forge_mod.BASEBALL_CHANNEL_ID, title="Fallback Ivy Build"),
            db_path=db_path,
            post_widget=False,
            allow_overlap=True,
        )
        with forge_mod.get_db_connection(db_path) as conn:
            row_fb = conn.execute("SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = ?", (res_fb["build_id"],)).fetchone()
        assert json.loads(row_fb["plan_json"])["created_by"] == "ivy"

    # 2. Explicit spec_author overrides active agent key
    monkeypatch.setenv("AGENT_NAME", "vulcan")
    res_override = forge_mod.enqueue_build(
        _sample_forge_plan(forge_mod.ZERO_CHAT_CHANNEL_ID, spec_author="  Zero "),
        db_path=db_path,
        post_widget=False,
        allow_overlap=True,
    )
    with forge_mod.get_db_connection(db_path) as conn:
        row_override = conn.execute(
            "SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = ?",
            (res_override["build_id"],),
        ).fetchone()
    assert json.loads(row_override["plan_json"])["created_by"] == "zero"
    assert forge_mod._resolve_build_spec_author(row_override) == "zero"

    # 3. Staged approval gate retains original Zero author even if approved later in Vulcan's process
    monkeypatch.setenv("AGENT_NAME", "zero")
    monkeypatch.setattr(
        forge_mod,
        "evaluate_plan_approval_gate",
        lambda *a, **kw: (True, ["Requires approval"]),
    )
    monkeypatch.setattr(forge_mod, "_post_decision_card_rest", lambda *a, **kw: None)
    staged = forge_mod.enqueue_build(
        _sample_forge_plan(forge_mod.ZERO_CHAT_CHANNEL_ID, title="Staged Zero Spec"),
        db_path=db_path,
        post_widget=False,
        allow_overlap=True,
        check_approval_gate=True,
    )
    assert staged["status"] == "awaiting_approval"
    staged_plan = json.loads(Path(staged["plan_file"]).read_text(encoding="utf-8"))
    assert staged_plan["created_by"] == "zero"

    monkeypatch.setenv("AGENT_NAME", "vulcan")
    approved_res = forge_mod.execute_decision(staged["decision_id"], db_path=db_path)
    assert approved_res["ok"] is True
    with forge_mod.get_db_connection(db_path) as conn:
        approved_row = conn.execute(
            "SELECT plan_json, origin_channel_id FROM forge_builds WHERE title = 'Staged Zero Spec' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert json.loads(approved_row["plan_json"])["created_by"] == "zero"
    assert forge_mod._resolve_build_spec_author(approved_row) == "zero"


def test_resolve_build_spec_author_explicit_and_legacy_fallback_ignores_vulcan_env(isolated_env, monkeypatch):
    """_resolve_build_spec_author honors explicit fields and falls back via origin_channel_id even when AGENT_NAME=vulcan."""
    db_path = isolated_env["db_path"]
    monkeypatch.setenv("AGENT_NAME", "vulcan")

    # Dict plans with explicit created_by / spec_author (case/whitespace normalized)
    assert forge_mod._resolve_build_spec_author({"created_by": "  IVY ", "origin_channel_id": forge_mod.ZERO_OPS_CHANNEL_ID}) == "ivy"
    assert forge_mod._resolve_build_spec_author({"spec_author": "Zero", "origin_channel_id": forge_mod.FORGE_CHANNEL_ID}) == "zero"
    assert forge_mod._resolve_build_spec_author({"created_by": "invalid", "spec_author": "vulcan"}) == "vulcan"

    # Legacy sqlite3.Row records (no created_by/spec_author in plan_json) must NOT attribute to Vulcan
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, plan_json, status, created_at, updated_at
            ) VALUES
                ('fg-leg-ivy', 'Legacy Ivy', 'Obj', '/workspace', 2, 0, ?, '{}', 'running', 1000, 1000),
                ('fg-leg-zero', 'Legacy Zero', 'Obj', '/workspace', 2, 0, ?, '{}', 'running', 1000, 1000),
                ('fg-leg-vulcan', 'Legacy Vulcan', 'Obj', '/workspace', 2, 0, ?, 'not-valid-json', 'running', 1000, 1000)
            """,
            (forge_mod.BASEBALL_CHANNEL_ID, forge_mod.ZERO_CHAT_CHANNEL_ID, forge_mod.FORGE_CHANNEL_ID),
        )
        ivy_row = conn.execute("SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = 'fg-leg-ivy'").fetchone()
        zero_row = conn.execute("SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = 'fg-leg-zero'").fetchone()
        vulcan_row = conn.execute("SELECT plan_json, origin_channel_id FROM forge_builds WHERE id = 'fg-leg-vulcan'").fetchone()

    assert forge_mod._resolve_build_spec_author(ivy_row) == "ivy"
    assert forge_mod._resolve_build_spec_author(zero_row) == "zero"
    assert forge_mod._resolve_build_spec_author(vulcan_row) == "vulcan"


def test_resolve_agent_avatar_url_caches_handles_gif_and_falls_back(isolated_env, monkeypatch):
    """_resolve_agent_avatar_url resolves & caches Zero/Ivy avatars via /users/{id} and falls back to Vulcan on errors."""
    import tools.bridge_state as bridge_state

    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "_VULCAN_AVATAR_URL_CACHE", {})
    monkeypatch.setattr(forge_mod, "_AGENT_AVATAR_URL_CACHE", {})
    monkeypatch.setattr(bridge_state, "ZERO_USER_ID", 1542285964213358633)
    monkeypatch.setattr(bridge_state, "IVY_USER_ID", 1541205716948353074)
    monkeypatch.setattr(
        forge_mod,
        "_resolve_vulcan_avatar_url",
        lambda token, db_path=None, forge_channel_id=None: "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128",
    )

    # Unmocked requests.get under pytest -> blocked, falls back cleanly without HTTP
    assert (
        forge_mod._resolve_agent_avatar_url("zero", "bot-tok-1", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )

    # Missing token skips /users/{id} and falls back to Vulcan
    assert (
        forge_mod._resolve_agent_avatar_url("ivy", None, db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )

    # 'vulcan' delegates directly to _resolve_vulcan_avatar_url
    assert (
        forge_mod._resolve_agent_avatar_url("vulcan", "bot-tok-1", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )

    get_calls: list[str] = []
    mode = {"zero": "ok_png", "ivy": "err_500"}

    def fake_get(url: str, headers=None, timeout=10):
        get_calls.append(url)
        resp = MagicMock()
        if url.endswith("/users/1542285964213358633"):
            if mode["zero"] == "ok_png":
                resp.status_code = 200
                resp.json.return_value = {"id": "1542285964213358633", "avatar": "zero_hash_1"}
            elif mode["zero"] == "no_avatar":
                resp.status_code = 200
                resp.json.return_value = {"id": "1542285964213358633", "avatar": None}
            return resp
        if url.endswith("/users/1541205716948353074"):
            if mode["ivy"] == "err_500":
                resp.status_code = 500
                return resp
            if mode["ivy"] == "exc":
                raise RuntimeError("network timeout")
            resp.status_code = 200
            resp.json.return_value = {"id": "1541205716948353074", "avatar": "a_ivy_anim"}
            return resp
        resp.status_code = 404
        return resp

    monkeypatch.setattr(forge_mod.requests, "get", fake_get)

    # Zero resolves and caches .png URL (second call hits cache with 0 extra HTTP requests)
    z1 = forge_mod._resolve_agent_avatar_url("zero", "bot-tok-1", db_path=db_path)
    z2 = forge_mod._resolve_agent_avatar_url("zero", "bot-tok-1", db_path=db_path)
    assert z1 == "https://cdn.discordapp.com/avatars/1542285964213358633/zero_hash_1.png?size=128"
    assert z2 == z1
    assert get_calls == ["https://discord.com/api/v10/users/1542285964213358633"]

    # Transient HTTP 500 & exception for Ivy are NOT cached, fall back to Vulcan, and recover on next 200 (.gif)
    assert (
        forge_mod._resolve_agent_avatar_url("ivy", "bot-tok-1", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )
    mode["ivy"] = "exc"
    assert (
        forge_mod._resolve_agent_avatar_url("ivy", "bot-tok-1", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )
    mode["ivy"] = "ok_gif"
    i1 = forge_mod._resolve_agent_avatar_url("ivy", "bot-tok-1", db_path=db_path)
    i2 = forge_mod._resolve_agent_avatar_url("ivy", "bot-tok-1", db_path=db_path)
    assert i1 == "https://cdn.discordapp.com/avatars/1541205716948353074/a_ivy_anim.gif?size=128"
    assert i2 == i1
    assert len([u for u in get_calls if u.endswith("1541205716948353074")]) == 3

    # HTTP 200 with avatar=None caches negative lookup and falls back to Vulcan without re-querying
    mode["zero"] = "no_avatar"
    assert (
        forge_mod._resolve_agent_avatar_url("zero", "bot-tok-2", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )
    assert (
        forge_mod._resolve_agent_avatar_url("zero", "bot-tok-2", db_path=db_path)
        == "https://cdn.discordapp.com/avatars/999/vulcan_fallback.png?size=128"
    )
    assert len([u for u in get_calls if u.endswith("1542285964213358633")]) == 2


def test_post_or_update_build_widget_renders_spec_author_avatar(isolated_env, monkeypatch):
    """post_or_update_build_widget renders the spec author's avatar URL in the Components V2 header thumbnail."""
    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "_VULCAN_AVATAR_URL_CACHE", {})
    monkeypatch.setattr(forge_mod, "_AGENT_AVATAR_URL_CACHE", {})
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: "fake-vulcan-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)

    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, touches_core_bridge,
                origin_channel_id, plan_json, status, created_at, updated_at
            ) VALUES ('fg-widget-ivy', 'Ivy Widget Build', 'Obj', '/workspace', 2, 0, ?, ?, 'running', 1000, 1000)
            """,
            (forge_mod.ZERO_CHAT_CHANNEL_ID, json.dumps({"created_by": "ivy"})),
        )
        conn.execute(
            """
            INSERT INTO forge_chunks (
                id, build_id, chunk_index, title, target_files_json, instructions, status
            ) VALUES ('fg-widget-ivy-c0', 'fg-widget-ivy', 0, 'Chunk 0', '["tools/forge.py"]', 'Do work', 'running')
            """
        )

    posted_payloads: list[dict] = []
    monkeypatch.setattr(
        forge_mod,
        "_resolve_agent_avatar_url",
        lambda agent_key, token, **kw: f"https://cdn.discordapp.com/avatars/test/{agent_key}.png?size=128",
    )
    monkeypatch.setattr(
        forge_mod,
        "_post_forge_channel_message",
        lambda payload, **kw: posted_payloads.append(payload) or 555666777,
    )

    msg_id = forge_mod.post_or_update_build_widget("fg-widget-ivy", db_path=db_path)
    assert msg_id == 555666777
    assert len(posted_payloads) == 1
    header = posted_payloads[0]["components"][0]["components"][0]
    assert header["type"] == 9
    assert header["accessory"]["media"]["url"] == "https://cdn.discordapp.com/avatars/test/ivy.png?size=128"


def test_brief_proposal_expires_at_event_start_timestamp(isolated_env, monkeypatch):
    """brief_proposal cards cap expires_at at event start and expire once event start passes."""
    from datetime import datetime, timezone

    db_path = isolated_env["db_path"]
    base_now = 1800000000.0
    monkeypatch.setattr(forge_mod.time, "time", lambda: base_now)

    # 1. ISO-8601 with timezone, 2 hours from now (< 72h TTL) -> capped at event start
    start_iso = datetime.fromtimestamp(base_now + 7200.0, tz=timezone.utc).isoformat()
    res_iso = forge_mod.stage_decision(
        category="brief",
        title="Dentist Appointment",
        summary="Schedule dentist appointment.",
        handler_type="brief_proposal",
        payload={"proposal_id": "prop-1", "action": "calendar.create", "args": {"summary": "Dentist", "start": start_iso}},
        db_path=db_path,
    )
    assert abs(res_iso["expires_at"] - (base_now + 7200.0)) < 1.0

    # 2. Numeric Unix epoch 10 days from now (> 72h TTL) -> capped by 72h TTL
    res_far = forge_mod.stage_decision(
        category="brief",
        title="Far Future Event",
        summary="Schedule next month.",
        handler_type="brief_proposal",
        payload={"proposal_id": "prop-2", "action": "calendar.create", "args": {"summary": "Next Month", "start": base_now + 864000.0}},
        db_path=db_path,
    )
    assert abs(res_far["expires_at"] - (base_now + forge_mod.DEFAULT_DECISION_TTL_SECONDS)) < 1.0

    # 3. Legacy row with 72h expires_at in DB whose naive PT event start has already passed -> expired by expire_stale_decisions & execute_decision
    past_naive_pt = datetime.fromtimestamp(base_now - 600.0, tz=forge_mod.PT_TZ).strftime("%Y-%m-%dT%H:%M:%S")
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json, channel_id, is_private, status, expires_at, created_at
            ) VALUES (?, 'brief', 'Past Brief Event', 'Stale event.', 'brief_proposal', ?, ?, 1, 'pending', ?, ?)
            """,
            (
                "dec-brief-past-1",
                json.dumps({"proposal_id": "prop-past-1", "action": "calendar.create", "args": {"start": past_naive_pt}}),
                forge_mod.ZERO_CHAT_CHANNEL_ID,
                base_now + 200000.0,
                base_now - 3600.0,
            ),
        )
        conn.execute(
            """
            INSERT INTO forge_decisions (
                id, category, title, summary, handler_type, payload_json, channel_id, is_private, status, expires_at, created_at
            ) VALUES (?, 'brief', 'Past Brief Event 2', 'Stale event 2.', 'brief_proposal', ?, ?, 1, 'pending', ?, ?)
            """,
            (
                "dec-brief-past-2",
                json.dumps({"proposal_id": "prop-past-2", "action": "calendar.create", "args": {"start": past_naive_pt}}),
                forge_mod.ZERO_CHAT_CHANNEL_ID,
                base_now + 200000.0,
                base_now - 3600.0,
            ),
        )

    exec_res = forge_mod.execute_decision("dec-brief-past-2", db_path=db_path)
    assert exec_res["ok"] is False
    assert "expired" in exec_res["error"].lower()

    expired = forge_mod.expire_stale_decisions(db_path=db_path)
    assert "dec-brief-past-1" in expired
    assert res_iso["decision_id"] not in expired


def test_decision_card_omits_edit_for_non_editable_handlers(isolated_env, monkeypatch):
    """_post_decision_card_rest and expire_stale_decisions omit Edit for bridge_reload and forge_enqueue."""
    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: "fake-token")
    monkeypatch.setattr(forge_mod, "_is_live_discord_blocked", lambda *a, **kw: False)

    posted: list[dict] = []
    patched: list[dict] = []

    class _FakeResp:
        status_code = 200

        def __init__(self, msg_id: int):
            self._msg_id = msg_id

        def json(self):
            return {"id": str(self._msg_id)}

    def fake_post(url, **kwargs):
        posted.append(kwargs["json"])
        return _FakeResp(1000 + len(posted))

    def fake_patch(url, **kwargs):
        patched.append(kwargs["json"])
        return _FakeResp(9999)

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)
    monkeypatch.setattr(forge_mod.requests, "patch", fake_patch)

    reload_res = forge_mod.stage_decision(
        category="ops",
        title="Reload Zero",
        summary="Reload bridge.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        ttl_seconds=-10.0,
        db_path=db_path,
        post_to_discord=True,
    )
    enqueue_res = forge_mod.stage_decision(
        category="forge",
        title="Enqueue Build",
        summary="Queue FORGE build.",
        handler_type="forge_enqueue",
        payload={"plan": {"title": "Test", "objective": "Obj", "repo": "/workspace", "tier": 2, "chunks": []}},
        ttl_seconds=-10.0,
        db_path=db_path,
        post_to_discord=True,
    )
    shell_res = forge_mod.stage_decision(
        category="ops",
        title="Run Diagnostics",
        summary="Run echo ok.",
        handler_type="shell",
        payload={"command": "echo ok"},
        ttl_seconds=-10.0,
        db_path=db_path,
        post_to_discord=True,
    )

    assert len(posted) == 3
    for preview_payload in posted:
        assert isinstance(preview_payload.get("content"), str) and preview_payload["content"].strip()
        assert preview_payload.get("allowed_mentions") == {"parse": []}
        assert "components" not in preview_payload
        assert "embeds" not in preview_payload

    assert len(patched) == 3
    upgrade_patches = patched[:3]

    reload_labels = [c["label"] for c in upgrade_patches[0]["components"][0]["components"]]
    enqueue_labels = [c["label"] for c in upgrade_patches[1]["components"][0]["components"]]
    shell_labels = [c["label"] for c in upgrade_patches[2]["components"][0]["components"]]
    assert reload_labels == ["Approve", "Dismiss"]
    assert enqueue_labels == ["Approve", "Dismiss"]
    assert shell_labels == ["Approve", "Edit", "Dismiss"]
    for up_payload in upgrade_patches:
        assert up_payload["content"] == ""
        assert len(up_payload["embeds"]) == 1
        assert all(c.get("disabled") is not True for c in up_payload["components"][0]["components"])

    expired = forge_mod.expire_stale_decisions(db_path=db_path)
    assert set(expired) >= {reload_res["decision_id"], enqueue_res["decision_id"], shell_res["decision_id"]}
    assert len(patched) == 6
    expire_patches = patched[3:]
    for payload_json in expire_patches:
        row_comps = payload_json["components"][0]["components"]
        assert all(c["disabled"] is True for c in row_comps)
        labels = [c["label"] for c in row_comps]
        if any(c["custom_id"].endswith(reload_res["decision_id"]) or c["custom_id"].endswith(enqueue_res["decision_id"]) for c in row_comps):
            assert labels == ["Approve", "Dismiss"]
        elif any(c["custom_id"].endswith(shell_res["decision_id"]) for c in row_comps):
            assert labels == ["Approve", "Edit", "Dismiss"]


def test_merge_verified_ref_into_default_branch_auto_rebases_on_concurrent_advance_and_aborts_on_conflict(tmp_path):
    """_merge_verified_ref_into_default_branch recovers cleanly when main advances concurrently and aborts on real conflicts."""
    import subprocess

    def _git(cwd, *args):
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Forge Test")
    _git(repo, "config", "user.email", "forge-test@example.com")
    (repo / "base.txt").write_text("line1\nline2\n", encoding="utf-8")
    (repo / "other.txt").write_text("init\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")

    # Worker branch creates non-conflicting commit on worker.txt
    _git(repo, "checkout", "-b", "worker-ok")
    (repo / "worker.txt").write_text("worker feature\n", encoding="utf-8")
    _git(repo, "add", "worker.txt")
    _git(repo, "commit", "-m", "worker feature")
    worker_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Main advances concurrently on other.txt, and repo HEAD is on a separate branch 'side-branch'
    # so naive cherry-pick would fail with "while repo HEAD is on side-branch"
    _git(repo, "checkout", "main")
    (repo / "other.txt").write_text("concurrent main advance\n", encoding="utf-8")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "concurrent advance on main")
    _git(repo, "checkout", "-b", "side-branch")

    res_ok = forge_mod._merge_verified_ref_into_default_branch(repo, "main", worker_sha, base_ref_label="worker-ok")
    assert res_ok["ok"] is True
    assert res_ok["sync_err"] == ""
    _git(repo, "checkout", "main")
    assert (repo / "worker.txt").read_text(encoding="utf-8") == "worker feature\n"
    assert (repo / "other.txt").read_text(encoding="utf-8") == "concurrent main advance\n"

    # Genuine content conflict on base.txt must abort cleanly without leaving CHERRY_PICK_HEAD or corrupting main
    _git(repo, "checkout", "-b", "worker-conflict", "main")
    (repo / "base.txt").write_text("worker conflicting edit\nline2\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "conflicting worker change")
    conflict_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "main")
    (repo / "base.txt").write_text("main conflicting edit\nline2\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "conflicting main change")
    main_before_sha = _git(repo, "rev-parse", "main").stdout.strip()

    res_conflict = forge_mod._merge_verified_ref_into_default_branch(repo, "main", conflict_sha, base_ref_label="worker-conflict")
    assert res_conflict["ok"] is False
    assert "conflicted" in res_conflict["sync_err"].lower()
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()
    assert _git(repo, "rev-parse", "main").stdout.strip() == main_before_sha
    assert _git(repo, "status", "--porcelain").stdout.strip() == ""


# ---------------------------------------------------------------------------
# 11. Concurrent Decision Card REST posting claim guard
# ---------------------------------------------------------------------------


def test_init_forge_db_adds_post_claimed_at_to_legacy_db(tmp_path, monkeypatch):
    """init_forge_db idempotently migrates legacy forge_decisions tables missing post_claimed_at."""
    legacy_db = tmp_path / "legacy_forge.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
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
            executing_started_at REAL,
            resolved_at REAL,
            receipt_text TEXT NOT NULL DEFAULT '',
            wake_prompt TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO forge_decisions (
            id, category, title, summary, handler_type, payload_json,
            channel_id, is_private, status, expires_at, created_at
        ) VALUES (
            'dec-legacy-1', 'ops', 'Legacy Card', 'Legacy summary.',
            'bridge_reload', '{}', 1542081375287640084, 1, 'pending', 9999999999, 9999990000
        );
        """
    )
    conn.commit()
    conn.close()

    forge_mod.init_forge_db(legacy_db)
    # Second call must also remain idempotent
    forge_mod.init_forge_db(legacy_db)

    with forge_mod.get_db_connection(legacy_db) as c2:
        cols = {r["name"] for r in c2.execute("PRAGMA table_info(forge_decisions)").fetchall()}
        assert "post_claimed_at" in cols

    monkeypatch.setattr(forge_mod.time, "time", lambda: 9999990010.0)
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"id": "777888999"}
    monkeypatch.setattr(forge_mod.requests, "post", lambda *a, **kw: resp)

    posted = forge_mod.post_pending_decision_cards(db_path=legacy_db, token="fake-tok")
    assert posted == ["dec-legacy-1"]


def test_concurrent_decision_card_posting_prevents_double_post(isolated_env, monkeypatch):
    """Concurrent stage_decision(post_to_discord=True) and post_pending_decision_cards() must only POST once."""
    db_path = isolated_env["db_path"]
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: "fake-tok")

    # Phase 1: In-flight HTTP POST from stage_decision while post_pending_decision_cards & _post_decision_card_rest run
    in_flight = threading.Event()
    release_post = threading.Event()
    post_calls: list[str] = []
    post_lock = threading.Lock()

    def slow_post(url, **kwargs):
        with post_lock:
            post_calls.append(url)
        in_flight.set()
        assert release_post.wait(timeout=5.0)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": "444555666"}
        return resp

    monkeypatch.setattr(forge_mod.requests, "post", slow_post)

    stage_result: dict = {}
    stage_errors: list[Exception] = []

    def _run_stage():
        try:
            res = forge_mod.stage_decision(
                category="ops",
                title="Concurrent Card",
                summary="Verify atomic claim prevents double post.",
                handler_type="bridge_reload",
                payload={"target_agent": "zero"},
                channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
                db_path=db_path,
                post_to_discord=True,
                token="fake-tok",
            )
            stage_result.update(res)
        except Exception as exc:
            stage_errors.append(exc)

    t1 = threading.Thread(target=_run_stage)
    t1.start()
    assert in_flight.wait(timeout=5.0)

    did = stage_result.get("decision_id")
    # Fetch decision_id from DB while stage_decision is blocked in requests.post
    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT id, post_claimed_at, message_id FROM forge_decisions").fetchone()
    assert row is not None
    did = row["id"]
    assert row["post_claimed_at"] is not None
    assert row["message_id"] is None

    # Concurrent sweepers must skip or fail claim cleanly without calling requests.post
    assert forge_mod.post_pending_decision_cards(db_path=db_path, token="fake-tok") == []
    assert forge_mod.post_pending_decision_cards(channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID, db_path=db_path, token="fake-tok") == []
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok") is None
    assert len(post_calls) == 1

    release_post.set()
    t1.join(timeout=5.0)
    assert not stage_errors
    assert stage_result["discord_message_id"] == 444555666

    with forge_mod.get_db_connection(db_path) as conn:
        final_row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert final_row["message_id"] == 444555666
    assert final_row["post_claimed_at"] is None

    # Phase 2: Pure barrier race between two _post_decision_card_rest threads
    staged2 = forge_mod.stage_decision(
        category="ops",
        title="Barrier Race Card",
        summary="Race two threads directly on _post_decision_card_rest.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
        db_path=db_path,
        post_to_discord=False,
    )
    did2 = staged2["decision_id"]
    race_calls: list[str] = []
    race_lock = threading.Lock()

    def race_post(url, **kwargs):
        with race_lock:
            race_calls.append(url)
        time.sleep(0.05)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": "888999000"}
        return resp

    monkeypatch.setattr(forge_mod.requests, "post", race_post)
    barrier = threading.Barrier(2)
    results: list[int | None] = []
    race_errors: list[Exception] = []

    def _racer():
        try:
            barrier.wait(timeout=5.0)
            results.append(forge_mod._post_decision_card_rest(did2, db_path=db_path, token="fake-tok"))
        except Exception as exc:
            race_errors.append(exc)

    r1 = threading.Thread(target=_racer)
    r2 = threading.Thread(target=_racer)
    r1.start()
    r2.start()
    r1.join(timeout=5.0)
    r2.join(timeout=5.0)

    assert not race_errors
    assert len(race_calls) == 1
    assert sorted(results, key=lambda x: -1 if x is None else x) == [None, 888999000]
    with forge_mod.get_db_connection(db_path) as conn:
        row2 = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did2,)).fetchone()
    assert row2["message_id"] == 888999000
    assert row2["post_claimed_at"] is None


def test_decision_post_claim_lease_active_and_expired_recovery(isolated_env, monkeypatch):
    """Active leases (<30s) are skipped by both callers; expired leases (>30s) are reclaimed and posted."""
    db_path = isolated_env["db_path"]
    base_now = 1800000000.0
    now_ref = {"t": base_now}
    monkeypatch.setattr(forge_mod.time, "time", lambda: now_ref["t"])

    staged = forge_mod.stage_decision(
        category="ops",
        title="Lease Test Card",
        summary="Verify lease active skip and expiry recovery.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    post_calls: list[str] = []

    def fake_post(url, **kwargs):
        post_calls.append(url)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": str(10000 + len(post_calls))}
        return resp

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)

    # Set an active lease 5 seconds ago (< DECISION_POST_CLAIM_TTL_SECONDS)
    active_claim_ts = base_now - 5.0
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_decisions SET post_claimed_at = ? WHERE id = ?", (active_claim_ts, did))

    assert forge_mod.post_pending_decision_cards(db_path=db_path, token="fake-tok") == []
    assert forge_mod.post_pending_decision_cards(channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID, db_path=db_path, token="fake-tok") == []
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok") is None
    assert post_calls == []

    # Advance clock past the 30s lease TTL -> expired lease reclaimed cleanly via channel_id branch
    now_ref["t"] = active_claim_ts + forge_mod.DECISION_POST_CLAIM_TTL_SECONDS + 1.0
    posted = forge_mod.post_pending_decision_cards(channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID, db_path=db_path, token="fake-tok")
    assert posted == [did]
    assert len(post_calls) == 1

    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert row["message_id"] == 10001
    assert row["post_claimed_at"] is None


def test_decision_post_claim_released_on_http_error_exception_and_cas_protected(isolated_env, monkeypatch):
    """HTTP >=300 and exceptions release post_claimed_at for retry without clobbering newer leases."""
    db_path = isolated_env["db_path"]
    now_ref = {"t": 1800000100.0}
    monkeypatch.setattr(forge_mod.time, "time", lambda: now_ref["t"])

    staged = forge_mod.stage_decision(
        category="ops",
        title="Retryable Card",
        summary="Verify failed REST attempts release claim.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    # Missing token early return must not leave a stale claim
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda **kw: None)
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token=None) is None
    with forge_mod.get_db_connection(db_path) as conn:
        assert conn.execute("SELECT post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()["post_claimed_at"] is None

    # 1. Non-2xx response releases claim immediately
    err_resp = MagicMock(status_code=500)
    monkeypatch.setattr(forge_mod.requests, "post", lambda *a, **kw: err_resp)
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok") is None
    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert row["message_id"] is None
    assert row["post_claimed_at"] is None

    # 2. Raised exception releases claim immediately
    def raise_post(*a, **kw):
        raise RuntimeError("transient network error")

    monkeypatch.setattr(forge_mod.requests, "post", raise_post)
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok") is None
    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert row["message_id"] is None
    assert row["post_claimed_at"] is None

    # 3. Immediate retry succeeds
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"id": "333444555"}
    monkeypatch.setattr(forge_mod.requests, "post", lambda *a, **kw: ok_resp)
    assert forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok") == 333444555

    # 4. CAS guard: slow failed caller cannot clobber a newer caller's lease
    staged2 = forge_mod.stage_decision(
        category="ops",
        title="CAS Lease Card",
        summary="Verify CAS release guard.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=forge_mod.ZERO_CHAT_CHANNEL_ID,
        db_path=db_path,
        post_to_discord=False,
    )
    did2 = staged2["decision_id"]
    newer_claim_ts = now_ref["t"] + 40.0

    def slow_fail_after_reclaim(*a, **kw):
        # Simulate newer caller taking over lease after expiry while caller 1 is in flight
        with forge_mod.get_db_connection(db_path) as c2:
            c2.execute("UPDATE forge_decisions SET post_claimed_at = ? WHERE id = ?", (newer_claim_ts, did2))
        return MagicMock(status_code=502)

    monkeypatch.setattr(forge_mod.requests, "post", slow_fail_after_reclaim)
    assert forge_mod._post_decision_card_rest(did2, db_path=db_path, token="fake-tok") is None
    with forge_mod.get_db_connection(db_path) as conn:
        row2 = conn.execute("SELECT post_claimed_at FROM forge_decisions WHERE id = ?", (did2,)).fetchone()
    assert row2["post_claimed_at"] == newer_claim_ts


# ---------------------------------------------------------------------------
# 12. Decision Card Plain-Text Push Preview POST->PATCH tests
# ---------------------------------------------------------------------------


def test_build_decision_card_push_preview_strips_markdown_and_truncates():
    """_build_decision_card_push_preview strips markdown/links, skips blank/duplicate lines, and caps length."""
    preview = forge_mod._build_decision_card_push_preview(
        title="**Reddit Draft:** [r/LocalLLaMA](https://reddit.com/r/LocalLLaMA)",
        summary="\n**  **\n**Reddit Draft:** [r/LocalLLaMA](https://reddit.com/r/LocalLLaMA)\n# Reply to `thread` in <#1542081375287640084>\nSecond line",
    )
    assert "**" not in preview
    assert "`" not in preview
    assert "https://" not in preview
    assert "<#1542081375287640084>" not in preview
    assert preview == "Reddit Draft: r/LocalLLaMA — Reply to thread in #zero-chat"
    assert len(preview) <= 140

    long_title = "Deploy critical production hotfix " * 6
    capped = forge_mod._build_decision_card_push_preview(long_title, "Extra summary details", max_chars=80)
    assert len(capped) == 80
    assert capped.endswith("...")
    assert " — " not in capped


def test_post_decision_card_rest_two_step_push_preview_post_patch(isolated_env, monkeypatch):
    """_post_decision_card_rest sends plain-text preview via POST then upgrades in-place via PATCH and logs history."""
    db_path = isolated_env["db_path"]
    channel_id = forge_mod.ZERO_CHAT_CHANNEL_ID
    staged = forge_mod.stage_decision(
        category="reddit",
        title="**u/RA_Zero Draft** [r/MachineLearning](https://reddit.com/r/ml)",
        summary="Drafting comment on `agents` architecture.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=channel_id,
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    post_calls: list[tuple[str, dict]] = []
    patch_calls: list[tuple[str, dict]] = []
    delete_calls: list[str] = []

    def fake_post(url, **kwargs):
        post_calls.append((url, kwargs["json"]))
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": "555666777"}
        return resp

    def fake_patch(url, **kwargs):
        patch_calls.append((url, kwargs["json"]))
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": "555666777"}
        return resp

    def fake_delete(url, **kwargs):
        delete_calls.append(url)
        return MagicMock(status_code=204)

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)
    monkeypatch.setattr(forge_mod.requests, "patch", fake_patch)
    monkeypatch.setattr(forge_mod.requests, "delete", fake_delete)

    msg_id = forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok")
    assert msg_id == 555666777
    assert delete_calls == []

    expected_url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    assert len(post_calls) == 1
    assert post_calls[0][0] == expected_url
    step1_json = post_calls[0][1]
    assert step1_json["allowed_mentions"] == {"parse": []}
    assert "**" not in step1_json["content"]
    assert "`" not in step1_json["content"]
    assert "https://" not in step1_json["content"]
    assert "u/RA_Zero Draft r/MachineLearning — Drafting comment on agents architecture." == step1_json["content"]
    assert "embeds" not in step1_json
    assert "components" not in step1_json

    assert len(patch_calls) == 1
    assert patch_calls[0][0] == f"{expected_url}/555666777"
    step2_json = patch_calls[0][1]
    assert step2_json["content"] == ""
    assert len(step2_json["embeds"]) == 1
    assert len(step2_json["components"]) == 1

    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert row["message_id"] == 555666777
    assert row["post_claimed_at"] is None

    recent = ch.get_recent_messages(channel_id, limit=5)
    entry = next(m for m in recent if m.get("id") == 555666777)
    assert "u/RA_Zero Draft" in entry["content"]
    assert "Drafting comment on" in entry["content"]


@pytest.mark.parametrize("patch_mode", ["http_error", "exception"])
def test_post_decision_card_rest_patch_failure_cleans_up_and_falls_back_to_single_post(
    isolated_env, monkeypatch, patch_mode
):
    """When step-2 PATCH fails, _post_decision_card_rest deletes the preview and falls back to single-POST."""
    db_path = isolated_env["db_path"]
    channel_id = forge_mod.ZERO_CHAT_CHANNEL_ID
    staged = forge_mod.stage_decision(
        category="ops",
        title="Fallback Card",
        summary="Verify preview cleanup and fallback POST.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        channel_id=channel_id,
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    post_calls: list[tuple[str, dict]] = []
    patch_calls: list[tuple[str, dict]] = []
    delete_calls: list[str] = []

    def fake_post(url, **kwargs):
        post_calls.append((url, kwargs["json"]))
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": str(2000 + len(post_calls))}
        return resp

    def fake_patch(url, **kwargs):
        patch_calls.append((url, kwargs["json"]))
        if patch_mode == "exception":
            raise RuntimeError("patch timeout")
        return MagicMock(status_code=500)

    def fake_delete(url, **kwargs):
        delete_calls.append(url)
        return MagicMock(status_code=204)

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)
    monkeypatch.setattr(forge_mod.requests, "patch", fake_patch)
    monkeypatch.setattr(forge_mod.requests, "delete", fake_delete)

    msg_id = forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok")
    assert msg_id == 2002

    expected_url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    assert len(post_calls) == 2
    assert post_calls[0][1]["allowed_mentions"] == {"parse": []}
    assert post_calls[1][1]["content"] == ""
    assert len(post_calls[1][1]["embeds"]) == 1
    assert len(post_calls[1][1]["components"]) == 1

    assert len(patch_calls) == 1
    assert patch_calls[0][0] == f"{expected_url}/2001"
    assert delete_calls == [f"{expected_url}/2001"]

    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute("SELECT message_id, post_claimed_at FROM forge_decisions WHERE id = ?", (did,)).fetchone()
    assert row["message_id"] == 2002
    assert row["post_claimed_at"] is None

    recent = ch.get_recent_messages(channel_id, limit=5)
    assert any(m.get("id") == 2002 for m in recent)


def test_post_decision_card_rest_preserves_single_post_when_patch_blocked(isolated_env, monkeypatch):
    """When requests.patch is unmocked/blocked under pytest, _post_decision_card_rest uses single-POST."""
    db_path = isolated_env["db_path"]
    staged = forge_mod.stage_decision(
        category="ops",
        title="Legacy Post Only",
        summary="Only requests.post is mocked.",
        handler_type="bridge_reload",
        payload={"target_agent": "zero"},
        db_path=db_path,
        post_to_discord=False,
    )
    did = staged["decision_id"]

    post_calls: list[dict] = []

    def fake_post(url, **kwargs):
        post_calls.append(kwargs["json"])
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"id": "3001"}
        return resp

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)

    msg_id = forge_mod._post_decision_card_rest(did, db_path=db_path, token="fake-tok")
    assert msg_id == 3001
    assert len(post_calls) == 1
    assert post_calls[0]["content"] == ""
    assert len(post_calls[0]["embeds"]) == 1
    assert len(post_calls[0]["components"]) == 1
