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

    # Shared Zero + Vulcan live modules (including backslash path normalization)
    for mod in (
        "tools/bridge.py",
        "tools\\bridge_checklist.py",
        "tools/channel_history.py",
        "tools/outbox.py",
        "tools/forge.py",
    ):
        assert forge_mod._detect_reload_target_agents("/workspace", [mod]) == ["zero", "vulcan"]

    # Zero/Vulcan repo aliases
    assert forge_mod._detect_reload_target_agents("zero-agent", ["tools/outbox.py"]) == ["zero", "vulcan"]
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


def test_dispatch_build_completion_stages_per_agent_reload_cards(isolated_env, monkeypatch):
    """dispatch_build_completion_to_origin auto-detects affected agents and stages one atomic card per agent."""
    db_path = isolated_env["db_path"]
    build_id = "fg-multi-reload-1"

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
    assert "**Approve Action:** Restarts the Ivy Discord bridge container" in by_agent["ivy"]["summary"]

    envelope = outbox_calls[0]["content"]
    assert "Zero, Vulcan, Ivy (3 cards)" in envelope


def test_dispatch_build_completion_skip_auto_reload_and_baseball_defer(isolated_env, monkeypatch):
    """skip_auto_reload suppresses reload cards, and #baseball Ivy builds defer REST posting when token is absent."""
    db_path = isolated_env["db_path"]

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

    assert forge_mod.dispatch_build_completion_to_origin("fg-skip-reload", db_path=db_path) is True
    assert "bridge_reload" not in outbox_calls[0]["content"]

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
