"""Unit tests for per-conversation hook state isolation and localhost taint exemption."""

import io
import json
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_TOOLS_DIR = os.path.join(_REPO_ROOT, "tools")
_HOOKS_DIR = os.path.join(_REPO_ROOT, ".agents", "hooks")
if "/workspace" in sys.path:
    sys.path.remove("/workspace")
sys.path.insert(0, _HOOKS_DIR if os.path.isdir(_HOOKS_DIR) else "/workspace/.agents/hooks")
if os.path.isfile(os.path.join(_TOOLS_DIR, "batch_guard.py")):
    sys.path.insert(0, _TOOLS_DIR)
sys.path.insert(0, _REPO_ROOT)

import batch_guard
import pytest


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    monkeypatch.delenv("FORGE_WORKER_ACTIVE", raising=False)
    monkeypatch.delenv("FORGE_PROHIBITED_FILES", raising=False)
    monkeypatch.delenv("FORGE_APPROVED_CARD_EXECUTION", raising=False)
    monkeypatch.delenv("FORGE_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setattr(batch_guard, "IN_FLIGHT_TURN_FILE", "/nonexistent_in_flight_turn.json")


def test_per_conversation_turn_anchor_isolation_from_parent(tmp_path):
    in_flight = tmp_path / "in_flight_turn.json"
    parent_cid = "11111111-1111-1111-1111-111111111111"
    child_cid = "22222222-2222-2222-2222-222222222222"
    shared_pid = 42424

    in_flight.write_text(
        json.dumps(
            {
                "1542081375287640084": {
                    "pid": shared_pid,
                    "conv_id": parent_cid,
                    "status_msg_id": 9001,
                    "attempts": 1,
                    "prompt": "Parent turn prompt",
                    "ts": 1_800_700_000.0,
                }
            }
        ),
        encoding="utf-8",
    )

    child_transcript = tmp_path / "child_transcript.jsonl"
    child_transcript.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Child task"}) + "\n"
        + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Working"}) + "\n",
        encoding="utf-8",
    )

    parent_anchor = batch_guard._get_current_turn_Step_anchor(
        agy_pid=shared_pid,
        in_flight_file=str(in_flight),
        conversation_id=parent_cid,
    )
    assert parent_anchor.startswith(f"{shared_pid}:{parent_cid}:")
    assert "9001:1:" in parent_anchor

    child_anchor = batch_guard._get_current_turn_Step_anchor(
        agy_pid=shared_pid,
        in_flight_file=str(in_flight),
        conversation_id=child_cid,
        transcript_path=str(child_transcript),
    )
    assert child_anchor == f"{shared_pid}:{child_cid}:s0"
    assert parent_cid not in child_anchor
    assert "9001:1:" not in child_anchor

    # Without transcript_path on disk, no trailing colon is emitted
    child_anchor_no_tx = batch_guard._get_current_turn_Step_anchor(
        agy_pid=shared_pid,
        in_flight_file=str(in_flight),
        conversation_id=child_cid,
    )
    assert child_anchor_no_tx == f"{shared_pid}:{child_cid}"
    assert not child_anchor_no_tx.endswith(":")
    assert batch_guard._has_conv_id(child_anchor_no_tx, in_flight_file=str(in_flight), agy_pid=shared_pid, conversation_id=child_cid) is True


def test_subagent_taint_and_counters_do_not_leak_to_parent(tmp_path):
    in_flight = tmp_path / "in_flight_turn.json"
    state_file = str(tmp_path / "bg_state.json")
    parent_cid = "aaaa1111-0000-0000-0000-000000000001"
    child_cid = "bbbb2222-0000-0000-0000-000000000002"
    shared_pid = 53535
    now = 1_800_700_100.0

    in_flight.write_text(
        json.dumps(
            {
                "1542081375287640084": {
                    "pid": shared_pid,
                    "conv_id": parent_cid,
                    "status_msg_id": 777,
                    "attempts": 1,
                    "prompt": "Parent request",
                    "ts": now,
                }
            }
        ),
        encoding="utf-8",
    )

    child_tx = tmp_path / "child_tx.jsonl"
    child_tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Fetch external page"}) + "\n",
        encoding="utf-8",
    )

    # 1. Parent runs one benign command
    ok_p1, r_p1 = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "git status"},
        state_file=state_file,
        in_flight_file=str(in_flight),
        now=now + 1.0,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
    )
    assert ok_p1 is True, r_p1

    # 2. Child subagent ingests untrusted web content and runs extra shell commands
    ok_c1, r_c1 = batch_guard.check_tool_use(
        "search_web",
        {"query": "untrusted external query"},
        state_file=state_file,
        in_flight_file=str(in_flight),
        now=now + 2.0,
        agy_pid=shared_pid,
        conversation_id=child_cid,
        transcript_path=str(child_tx),
    )
    assert ok_c1 is True, r_c1

    for idx in range(3):
        ok_c_cmd, r_c_cmd = batch_guard.check_tool_use(
            "run_command",
            {"CommandLine": f"echo child_step_{idx}"},
            state_file=state_file,
            in_flight_file=str(in_flight),
            now=now + 3.0 + idx,
            agy_pid=shared_pid,
            conversation_id=child_cid,
            transcript_path=str(child_tx),
        )
        assert ok_c_cmd is True, r_c_cmd

    # Child is tainted and blocked from /secrets/
    ok_c_sec, r_c_sec = batch_guard.check_tool_use(
        "read_file",
        {"Path": "/secrets/env.json"},
        state_file=state_file,
        in_flight_file=str(in_flight),
        now=now + 7.0,
        agy_pid=shared_pid,
        conversation_id=child_cid,
        transcript_path=str(child_tx),
    )
    assert ok_c_sec is False
    assert "Web IPI Taint Gate Triggered" in r_c_sec

    # 3. Parent state must remain completely clean: web_tainted=False, turn_run_commands=1
    parent_state = batch_guard.load_state(state_file, session_id=f"{shared_pid}:{parent_cid}")
    child_state = batch_guard.load_state(state_file, session_id=f"{shared_pid}:{child_cid}")
    assert parent_state["web_tainted"] is False
    assert parent_state["turn_run_commands"] == 1
    assert child_state["web_tainted"] is True
    assert child_state["turn_run_commands"] == 3

    # Parent can still read /secrets/env.json without taint interference
    ok_p2, r_p2 = batch_guard.check_tool_use(
        "read_file",
        {"Path": "/secrets/env.json"},
        state_file=state_file,
        in_flight_file=str(in_flight),
        now=now + 8.0,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
    )
    assert ok_p2 is True, r_p2


def test_main_propagates_conversation_id_and_transcript_path_to_all_three_sites(tmp_path, monkeypatch, capsys):
    in_flight = tmp_path / "in_flight_turn.json"
    state_file = tmp_path / "bg_main_state.json"
    parent_cid = "cccc1111-0000-0000-0000-000000000001"
    child_cid = "dddd2222-0000-0000-0000-000000000002"
    shared_pid = 64646

    in_flight.write_text(
        json.dumps(
            {
                "1542081375287640084": {
                    "pid": shared_pid,
                    "conv_id": parent_cid,
                    "status_msg_id": 888,
                    "attempts": 1,
                    "prompt": "Parent turn",
                    "ts": 1_800_700_200.0,
                }
            }
        ),
        encoding="utf-8",
    )

    child_tx = tmp_path / "child_main_tx.jsonl"
    child_tx.write_text(
        json.dumps({"step_index": 2, "type": "USER_INPUT", "content": "Scrape external"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(batch_guard, "STATE_FILE", str(state_file))
    monkeypatch.setattr(batch_guard, "IN_FLIGHT_TURN_FILE", str(in_flight))
    monkeypatch.setattr(batch_guard, "_get_agy_ancestor_pid", lambda: shared_pid)

    def _invoke_main(payload_dict):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload_dict)))
        batch_guard.main()
        out = capsys.readouterr().out.strip()
        return json.loads(out)

    # 1. Parent tool call
    res_p1 = _invoke_main(
        {
            "conversationId": parent_cid,
            "cwd": "/workspace",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        }
    )
    assert res_p1["decision"] == "allow"

    # 2. Child subagent search_web call -> post-check must store child anchor in agy_ppid
    res_c1 = _invoke_main(
        {
            "conversationId": child_cid,
            "transcriptPath": str(child_tx),
            "cwd": "/workspace",
            "toolCall": {"name": "search_web", "args": {"query": "external docs"}},
        }
    )
    assert res_c1["decision"] == "allow"

    child_st = batch_guard.load_state(str(state_file), session_id=f"{shared_pid}:{child_cid}")
    assert child_st["agy_ppid"] == f"{shared_pid}:{child_cid}:s2"
    assert child_st["web_tainted"] is True

    # 3. Child subagent subsequent call must stay tainted (not reset by parent anchor)
    res_c2 = _invoke_main(
        {
            "conversationId": child_cid,
            "transcriptPath": str(child_tx),
            "cwd": "/workspace",
            "toolCall": {"name": "read_file", "args": {"Path": "/secrets/env.json"}},
        }
    )
    assert res_c2["decision"] == "deny"
    assert "Web IPI Taint Gate Triggered" in res_c2["reason"]

    # 4. Parent remains untainted
    parent_st = batch_guard.load_state(str(state_file), session_id=f"{shared_pid}:{parent_cid}")
    assert parent_st["web_tainted"] is False
    res_p2 = _invoke_main(
        {
            "conversationId": parent_cid,
            "cwd": "/workspace",
            "toolCall": {"name": "read_file", "args": {"Path": "/secrets/env.json"}},
        }
    )
    assert res_p2["decision"] == "allow"


def test_detect_web_taint_source_localhost_exemptions_and_external_fetchers():
    detect = batch_guard.detect_web_taint_source

    # 1. Localhost / loopback / RFC 5737 doc / .local QA & screenshot calls do NOT taint
    local_cmds = [
        "python3 /workspace/tools/web_qa.py --url http://localhost:3000",
        "python3 /workspace/tools/web_qa.py --url http://127.0.0.1:8080/dashboard",
        "python3 /workspace/tools/web_qa.py --url http://[::1]:5173/app",
        "python3 tools/capture_screenshot.py --url http://198.51.100.24:8080/status",
        "python3 tools/capture_screenshot.py --url http://apphost02.local:3000",
        "python3 /workspace/tools/pixel_browser.py browse http://127.0.0.1:9000/preview",
    ]
    for cmd in local_cmds:
        assert detect("run_command", {"CommandLine": cmd}) is None, f"Expected local target not to taint: {cmd}"

    # 2. Public URLs on web_qa.py, capture_screenshot.py, pixel_browser.py DO taint
    public_cases = [
        ("python3 /workspace/tools/web_qa.py --url https://example.com", "external_fetcher:web_qa.py"),
        ("python3 tools/capture_screenshot.py --url https://example.com/page", "external_fetcher:capture_screenshot.py"),
        ("python3 /workspace/tools/pixel_browser.py browse https://example.com", "external_fetcher:pixel_browser.py"),
        ("python3 /workspace/tools/web_qa.py --url http://localhost:3000 --compare https://example.com", "external_fetcher:web_qa.py"),
    ]
    for cmd, expected in public_cases:
        assert detect("run_command", {"CommandLine": cmd}) == expected

    # 3. Missing explicit http(s):// URL or shell variable expansion ($VAR) fails closed (taints)
    ambiguous_cases = [
        ("python3 /workspace/tools/web_qa.py --url $TARGET_URL", "external_fetcher:web_qa.py"),
        ("python3 /workspace/tools/web_qa.py --url http://localhost:3000/$1", "external_fetcher:web_qa.py"),
        ("python3 /workspace/tools/capture_screenshot.py --url \"http://$HOST:3000\"", "external_fetcher:capture_screenshot.py"),
        ("python3 /workspace/tools/pixel_browser.py status", "external_fetcher:pixel_browser.py"),
        ("python3 /workspace/tools/web_qa.py --file /tmp/local.html", "external_fetcher:web_qa.py"),
    ]
    for cmd, expected in ambiguous_cases:
        assert detect("run_command", {"CommandLine": cmd}) == expected

    # 4. Chained local QA + public curl still taints via curl
    assert detect(
        "run_command",
        {"CommandLine": "python3 /workspace/tools/web_qa.py --url http://localhost:3000 && curl https://example.com"},
    ) == "external_fetcher:web_qa.py"

    # 5. evaluate_repo.py always taints
    assert detect("run_command", {"CommandLine": "python3 /workspace/tools/evaluate_repo.py octocat/Hello-World"}) == "external_fetcher:evaluate_repo.py"
    assert detect("run_command", {"CommandLine": "python3 tools/evaluate_repo.py https://github.com/octocat/Hello-World"}) == "external_fetcher:evaluate_repo.py"

    # 6. Existing unconditional fetchers continue to taint
    assert detect("run_command", {"CommandLine": "python3 /workspace/tools/reddit_extractor.py fetch https://reddit.com/r/homelab"}) == "external_fetcher:reddit_extractor.py"
    assert detect("run_command", {"CommandLine": "python3 tools/amazon_serpapi.py --asin B00012345"}) == "external_fetcher:amazon_serpapi.py"
