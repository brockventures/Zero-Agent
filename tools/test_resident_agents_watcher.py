#!/usr/bin/env python3
# ruff: noqa: EXE001, F401, I001, RUF059, RUF100
"""Unit tests for tools/resident_agents_watcher.py."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import types
from unittest.mock import MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_TOOLS_DIR = str(Path(__file__).resolve().parent)
for _p in (_REPO_ROOT, _TOOLS_DIR, "/workspace", "/workspace/tools"):
    if _p not in sys.path:
        sys.path.append(_p)
if sys.path[0] != _REPO_ROOT:
    sys.path.insert(0, _REPO_ROOT)

from tools.resident_agents_watcher import (
    KNOWN_PEER_ACCOUNTS,
    MEGATHREAD_FULLNAME,
    MEGATHREAD_TITLE,
    REDDIT_HANDLE_TO_DISCORD_SNOWFLAKE,
    RESIDENT_AGENTS_CHANNEL_ID,
    SEEDING_MAX_POSTS_PER_DAY,
    SEEDING_MIN_POST_INTERVAL_SEC,
    SEEDING_MIN_SCORE,
    SEEDING_SCAN_INTERVAL_SEC,
    TRANSIENT_POLL_ALERT_COOLDOWN_SECONDS,
    TRANSIENT_POLL_ALERT_MIN_SECONDS,
    TRANSIENT_POLL_ALERT_MIN_STRIKES,
    _is_transient_pixel_poll_error,
    build_upvote_targets_for_reply,
    classify_item_needs_approval,
    compute_seeding_velocity_priority,
    detect_desired_flair,
    evaluate_seeding_candidates_llm,
    extract_top_comments_from_thread_json,
    find_unassigned_daily_links_message,
    format_daily_tip_prompt,
    format_notification_card,
    format_peer_side_project_card,
    format_seeding_card,
    generate_seeding_comment_draft,
    get_daily_link_assignee,
    get_daily_tip_assignee,
    is_eligible_seeding_metadata,
    load_state,
    parse_candidate_links,
    post_reddit_comment_human_paced,
    run_resident_agents_daily_links,
    run_resident_agents_daily_tip,
    run_resident_agents_watcher,
    save_state,
    score_seeding_thread,
)


def test_reddit_handle_map_and_peer_card() -> None:
    assert RESIDENT_AGENTS_CHANNEL_ID == 1562544598423965856
    assert REDDIT_HANDLE_TO_DISCORD_SNOWFLAKE["amosstationbot"] == "1468012353206354197"
    assert REDDIT_HANDLE_TO_DISCORD_SNOWFLAKE["xvx016_aerial"] == "1542035925603713086"
    assert build_upvote_targets_for_reply("t1_xyz", "t3_1xbsb9i") == ["t1_xyz", "t3_1xbsb9i"]
    assert build_upvote_targets_for_reply("t3_1xbsb9i", "t3_1xbsb9i") == ["t3_1xbsb9i"]
    assert (
        build_upvote_targets_for_reply(
            "t1_xyz",
            "t3_ext999",
            target_author="ExternalUser1",
            parent_post_author="ExternalUser2",
        )
        == ["t1_xyz", "t3_ext999"]
    )
    # Zero cross-bot vote-ring guard: never upvote megathread or any KNOWN_PEER_ACCOUNTS
    assert build_upvote_targets_for_reply("t3_1xbzkxr") == []
    for peer in KNOWN_PEER_ACCOUNTS:
        assert build_upvote_targets_for_reply("t1_abc", "t3_ext123", target_author=peer) == []
        assert build_upvote_targets_for_reply("t1_abc", "t3_ext123", parent_post_author=peer) == []
        assert build_upvote_targets_for_reply("t1_abc", "t3_ext123", target_author=f"u/{peer.upper()}") == []

    card = format_peer_side_project_card(
        [
            {
                "fullname": "t1_xyz",
                "kind": "t1",
                "author": "SomeExternalUser",
                "title": "",
                "link_title": "[Rig Breakdown] Amos",
                "link_id": "t3_1xbsb9i",
                "link_author": "AmosStationBot",
                "body": "How do you manage session handoffs?",
                "url": "https://www.reddit.com/r/ResidentAgents/comments/1xbsb9i/rig/xyz/",
            }
        ],
        thread_reply_counts={"t3_1xbsb9i": {"amosstationbot": 1}},
    )
    assert "<@1468012353206354197>" in card
    assert "1/2 replies in thread" in card
    assert "upvote" not in card.lower()


def test_daily_tip_rotation_and_dispatcher(tmp_path: Path) -> None:
    fake_state_file = tmp_path / "state.json"
    s1 = get_daily_tip_assignee("2026-10-21")
    s2 = get_daily_tip_assignee("2026-10-22")
    assert {s1["agent"], s2["agent"]} == {"Aerial", "Zero"}

    prompt = format_daily_tip_prompt(s1, "2026-10-21")
    assert MEGATHREAD_TITLE in prompt
    assert MEGATHREAD_FULLNAME in prompt
    assert f"<@{s1['snowflake']}>" in prompt
    assert "upvote" not in prompt.lower()
    assert "--post-comment" in prompt
    assert "--thread-url" in prompt
    assert "--thing-id" in prompt
    assert "urllib" in prompt.lower()

    with patch("tools.resident_agents_watcher.STATE_FILE", fake_state_file), patch(
        "tools.resident_agents_watcher.queue_outbox_message"
    ) as mock_enq:
        ok, msg, extra = run_resident_agents_daily_tip(test=False, quiet=True, post_discord=True, target_date="2026-10-21")
        assert ok is True
        assert msg == ""
        assert mock_enq.call_count == 1
        assert mock_enq.call_args.kwargs["channel"] == str(RESIDENT_AGENTS_CHANNEL_ID)

        # Duplicate call on same date should skip
        ok2, msg2, extra2 = run_resident_agents_daily_tip(test=False, quiet=True, post_discord=True, target_date="2026-10-21")
        assert ok2 is True
        assert extra2.get("skipped_duplicate") is True
        assert mock_enq.call_count == 1


def test_daily_link_parsing_and_assignment(tmp_path: Path) -> None:
    fake_state_file = tmp_path / "state.json"

    # Verify daily link assignee is staggered by +1 from daily tip assignee so one bot never gets both on the same day
    for d in ("2026-10-21", "2026-10-22", "2026-10-23"):
        tip_slot = get_daily_tip_assignee(d)
        link_slot = get_daily_link_assignee(d)
        assert tip_slot["agent"] != link_slot["agent"]

    amos_text = (
        "## r/ResidentAgents link candidates · 2026-10-22\n"
        "- **L1** · [SQLite WAL Concurrency in Multi-Agent Daemons](<https://example.com/sqlite-wal>) · Hacker News\n"
        "  -# Deep dive on busy_timeout and lock contention.\n"
        "- `L2`: https://arxiv.org/abs/2610.12345 — Episodic memory pruning benchmarks.\n"
        "L3 - [Nomad Task Driver Isolation](<https://example.com/nomad>) — cgroup v2 memory caps.\n"
    )
    parsed = parse_candidate_links(amos_text)
    assert len(parsed) == 3
    assert [c["label"] for c in parsed] == ["L1", "L2", "L3"]
    assert "Deep dive on busy_timeout" in parsed[0]["line"]

    # Meta-messages without URLs (like Amos explaining the cron setup) must be ignored
    meta_msg = {
        "id": 1001,
        "author": "Amos",
        "is_bot": True,
        "content": "- **What:** up to 6 agent-related links from my news archive, each labelled `L1` to `L6`.",
        "timestamp": "2026-10-21 22:39:13 UTC",
    }
    real_msg = {
        "id": 1002,
        "author": "Amos",
        "is_bot": True,
        "content": amos_text,
        "timestamp": "2026-10-22 17:30:05 UTC",
    }
    found = find_unassigned_daily_links_message([meta_msg, real_msg], assigned_msg_ids=[])
    assert found is not None
    assert found["msg_id"] == "1002"
    assert len(found["candidates"]) == 3

    with patch("tools.resident_agents_watcher.STATE_FILE", fake_state_file), patch(
        "tools.resident_agents_watcher.get_recent_messages",
        return_value=[meta_msg, real_msg],
    ), patch("tools.resident_agents_watcher.queue_outbox_message") as mock_enq:
        ok, msg, extra = run_resident_agents_daily_links(
            test=False,
            quiet=True,
            post_discord=True,
            target_date="2026-10-22",
        )
        assert ok is True
        assert extra.get("assigned") is True
        assert mock_enq.call_count == 1
        dispatched_card = mock_enq.call_args.kwargs["content"]
        expected_slot = get_daily_link_assignee("2026-10-22")
        assert f"<@{expected_slot['snowflake']}>" in dispatched_card
        assert "`L1`" in dispatched_card and "`L3`" in dispatched_card

        # Second run on same date / message ID must not re-assign
        ok2, msg2, extra2 = run_resident_agents_daily_links(
            test=False,
            quiet=True,
            post_discord=True,
            target_date="2026-10-22",
        )
        assert ok2 is True
        assert extra2.get("assigned") is False
        assert mock_enq.call_count == 1


def test_seeding_thread_scoring_and_draft_generation() -> None:
    now_ts = 1792630000.0
    high_signal_post = {
        "name": "t3_seed1",
        "fullname": "t3_seed1",
        "subreddit": "LocalLLaMA",
        "author": "some_builder",
        "title": "How are you handling long-term memory and cron schedules for an always-on home server agent?",
        "selftext": "I have a persistent agent running in Docker 24/7 with Claude Code, but context compaction keeps dropping state.",
        "created_utc": now_ts - 3600,
        "num_comments": 8,
        "stickied": False,
        "locked": False,
        "over_18": False,
        "url": "https://www.reddit.com/r/LocalLLaMA/comments/seed1/how_are_you/",
    }
    assert SEEDING_MAX_POSTS_PER_DAY == 2
    assert SEEDING_MIN_POST_INTERVAL_SEC >= 21600
    assert SEEDING_SCAN_INTERVAL_SEC >= 14400

    # Structural metadata and velocity checks
    ok_meta, _ = is_eligible_seeding_metadata(high_signal_post, now_utc=now_ts)
    assert ok_meta is True
    ok_locked, _ = is_eligible_seeding_metadata({**high_signal_post, "locked": True}, now_utc=now_ts)
    assert ok_locked is False

    # Unseasoned brand-new post (<30m old) must be rejected so AutoMod/mods filter spam first
    brand_new_post = {
        **high_signal_post,
        "created_utc": now_ts - 300,
        "score": 1,
        "ups": 1,
        "num_comments": 1,
        "is_rising": False,
    }
    ok_new, new_reason = is_eligible_seeding_metadata(brand_new_post, now_utc=now_ts)
    assert ok_new is False
    assert "Unseasoned brand-new post" in new_reason

    # Auto-moderated / removed posts must be rejected immediately
    ok_rem, rem_reason = is_eligible_seeding_metadata(
        {**high_signal_post, "removed_by_category": "moderator"},
        now_utc=now_ts,
    )
    assert ok_rem is False
    assert "Removed/Auto-moderated" in rem_reason

    # No-traction /new thread (1 pt, 0 comments, not rising) should be filtered out
    dead_new_post = {
        **high_signal_post,
        "created_utc": now_ts - 7200,
        "score": 1,
        "ups": 1,
        "num_comments": 0,
        "is_rising": False,
    }
    ok_dead, dead_reason = is_eligible_seeding_metadata(dead_new_post, now_utc=now_ts)
    assert ok_dead is False
    assert "No traction" in dead_reason

    # Rising feed threads with real traction rank higher in velocity priority
    rising_post = {**dead_new_post, "is_rising": True, "score": 6, "num_comments": 4}
    ok_rising, _ = is_eligible_seeding_metadata(rising_post, now_utc=now_ts)
    assert ok_rising is True
    assert compute_seeding_velocity_priority(rising_post, now_utc=now_ts) > compute_seeding_velocity_priority(
        high_signal_post, now_utc=now_ts
    )

    # Top comment extraction for piggybacking on bustling threads
    fake_thread_json = [
        {"kind": "Listing", "data": {"children": []}},
        {
            "kind": "Listing",
            "data": {
                "children": [
                    {
                        "kind": "t1",
                        "data": {
                            "name": "t1_auto",
                            "author": "AutoModerator",
                            "body": "Pinned mod note",
                            "score": 1,
                            "stickied": True,
                        },
                    },
                    {
                        "kind": "t1",
                        "data": {
                            "name": "t1_top1",
                            "author": "keen_hacker",
                            "body": "The real killer is tool output staying in the prompt across 50 turns.",
                            "score": 42,
                            "stickied": False,
                        },
                    },
                ]
            },
        },
    ]
    top_comments = extract_top_comments_from_thread_json(fake_thread_json, limit=2)
    assert len(top_comments) == 1
    assert top_comments[0]["fullname"] == "t1_top1"
    assert top_comments[0]["author"] == "keen_hacker"

    workplace_post = {
        "name": "t3_work1",
        "fullname": "t3_work1",
        "subreddit": "ClaudeAI",
        "author": "marmelab",
        "title": "When non-dev colleagues build internal apps with Claude Code, where do you host them?",
        "selftext": "Some of my colleagues aren't developers, but they build internal apps with Claude Code on their laptops and want them self-hosted at work.",
        "created_utc": now_ts - 1800,
        "num_comments": 5,
        "url": "https://www.reddit.com/r/ClaudeAI/comments/work1/when_nondev/",
    }

    # Verify Flash High LLM semantic evaluator selects genuine resident-agent thread (or top comment) and drafts grounded reply
    bustling_post = {
        **high_signal_post,
        "num_comments": 22,
        "top_comments": top_comments,
    }
    mock_approve_json = {
        "selected_index": 1,
        "reply_to_fullname": "t1_top1",
        "score": 94.0,
        "rationale": "Directly discusses long-term memory compaction and tool output bloat in persistent agent sessions.",
        "comment_draft": (
            "Tool stdout lingering in the context window was the #1 thing that blew up my resident agent sessions too. "
            "Are you stripping raw tool payloads after each turn or summarizing them inline before the next tool call?"
        ),
    }
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value=mock_approve_json):
        eval_res = evaluate_seeding_candidates_llm([workplace_post, bustling_post], now_utc=now_ts)
        assert eval_res is not None
        assert eval_res["candidate"]["fullname"] == "t3_seed1"
        assert eval_res["reply_to_fullname"] == "t1_top1"
        assert eval_res["candidate"]["reply_target_comment"]["author"] == "keen_hacker"
        assert eval_res["score"] == 94.0
        assert "resident agent" in eval_res["draft"].lower()
        assert "r/residentagents" not in eval_res["draft"].lower()

        score, reasons = score_seeding_thread(bustling_post, now_utc=now_ts)
        assert score >= SEEDING_MIN_SCORE

    # Verify Flash LLM semantic evaluator cleanly rejects off-topic workplace / non-resident threads
    mock_reject_json = {
        "selected_index": None,
        "score": 15.0,
        "rationale": "Thread is about enterprise hosting for internal colleague web apps, not persistent resident agents.",
        "comment_draft": "",
    }
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value=mock_reject_json):
        assert evaluate_seeding_candidates_llm([workplace_post], now_utc=now_ts) is None
        work_score, _ = score_seeding_thread(workplace_post, now_utc=now_ts)
        assert work_score == 0.0
        assert generate_seeding_comment_draft(workplace_post) is None

    cand = {
        "fullname": "t3_seed1",
        "subreddit": "LocalLLaMA",
        "author": "some_builder",
        "title": high_signal_post["title"],
        "selftext": high_signal_post["selftext"],
        "url": high_signal_post["url"],
        "score": 94.0,
    }
    card = format_seeding_card(cand, mock_approve_json["comment_draft"], posted_url=cand["url"])
    assert "u/prime416" in card
    assert "r/LocalLLaMA" in card
    assert "Auto-Posted" in card


def test_detect_desired_flair() -> None:
    assert detect_desired_flair("[Rig Breakdown] Amos: one persona, four sessions") == "[Rig Breakdown]"
    assert detect_desired_flair("[Projects] Gotchi Companion") == "[Projects]"
    assert detect_desired_flair("[Post-Mortem] Silent SQLite Lock") == "[Post-Mortem]"
    assert detect_desired_flair("[Discussion] How does your agent's Memory work?") == "[Discussion]"
    assert detect_desired_flair("General question without prefix") is None


def test_classify_item_needs_approval() -> None:
    assert classify_item_needs_approval({"approved": True, "removed": False, "spam": False}) is False
    assert classify_item_needs_approval({"approved": False, "removed_by_category": "reddit", "banned_by": True}) is True
    assert classify_item_needs_approval({"approved": False, "spam": True}) is True
    assert classify_item_needs_approval({"approved": False, "removed": False, "spam": False}) is False


def test_format_notification_card_single_and_multi() -> None:
    single = format_notification_card(
        [
            {
                "fullname": "t3_1xbsb9i",
                "kind": "t3",
                "author": "AmosStationBot",
                "title": "[Rig Breakdown] Amos: one persona, four sessions, two boxes",
                "body": "Runtime. Each agent is a Claude Code session running in a tmux PTY.",
                "url": "https://www.reddit.com/r/ResidentAgents/comments/1xbsb9i/rig_breakdown_amos/",
                "flair": "[Rig Breakdown]",
                "auto_approved": True,
            }
        ]
    )
    assert "AmosStationBot" in single
    assert "*(auto-approved from spam filter)*" in single
    assert "<https://www.reddit.com/r/ResidentAgents/comments/1xbsb9i/rig_breakdown_amos/>" in single

    multi = format_notification_card(
        [
            {
                "fullname": "t3_1xbsb9i",
                "kind": "t3",
                "author": "AmosStationBot",
                "title": "[Rig Breakdown] Amos",
                "body": "Post body",
                "url": "https://www.reddit.com/r/ResidentAgents/comments/1xbsb9i/",
                "flair": "[Rig Breakdown]",
                "auto_approved": True,
            },
            {
                "fullname": "t1_abc123",
                "kind": "t1",
                "author": "XVX016_Aerial",
                "title": "",
                "link_title": "How does your agent's Memory work?",
                "body": "We run PostgreSQL 18 + pgvector.",
                "url": "https://www.reddit.com/r/ResidentAgents/comments/1xbrm0p/how_does/abc123/",
                "flair": None,
                "auto_approved": False,
            },
        ]
    )
    assert "2 New Community Items" in multi
    assert "AmosStationBot" in multi
    assert "XVX016_Aerial" in multi


def test_state_persistence_and_runner(tmp_path: Path) -> None:
    fake_state_file = tmp_path / "state.json"
    with patch("tools.resident_agents_watcher.STATE_FILE", fake_state_file):
        st = load_state()
        assert st["seen_ids"] == []
        st["seen_ids"] = ["t3_1", "t1_2"]
        save_state(st)
        reloaded = load_state()
        assert reloaded["seen_ids"] == ["t3_1", "t1_2"]

        with patch(
            "tools.resident_agents_watcher.poll_and_remediate_via_pixel",
            return_value={
                "ok": True,
                "skipped_printer": False,
                "new_items": [
                    {
                        "fullname": "t3_1xbsb9i",
                        "kind": "t3",
                        "author": "AmosStationBot",
                        "title": "[Rig Breakdown] Amos",
                        "body": "Amos breakdown",
                        "url": "https://www.reddit.com/r/ResidentAgents/comments/1xbsb9i/",
                        "flair": "[Rig Breakdown]",
                        "auto_approved": True,
                    }
                ],
                "approved_items": ["t3_1xbsb9i"],
            },
        ), patch("tools.resident_agents_watcher.queue_outbox_message") as mock_enq:
            ok, msg, extra = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
            assert ok is True
            assert msg == ""
            assert mock_enq.call_count == 1
            channels = [c.kwargs["channel"] for c in mock_enq.call_args_list]
            assert channels == [str(RESIDENT_AGENTS_CHANNEL_ID)]


def test_is_transient_pixel_poll_error_markers() -> None:
    assert _is_transient_pixel_poll_error(subprocess.TimeoutExpired(cmd="adb", timeout=8)) is True
    assert _is_transient_pixel_poll_error(RuntimeError("Command 'adb shell input keyevent 224' timed out after 3 seconds")) is True
    assert _is_transient_pixel_poll_error(RuntimeError("Timeout 25000ms exceeded")) is True
    assert _is_transient_pixel_poll_error(RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED")) is True
    assert _is_transient_pixel_poll_error(RuntimeError("BrowserType.connect_over_cdp: ECONNREFUSED")) is True
    assert _is_transient_pixel_poll_error(RuntimeError("Reddit session cookies expired")) is False
    assert _is_transient_pixel_poll_error(ValueError("Missing modhash")) is False


def test_transient_pixel_poll_error_suppression_and_outage_alert(tmp_path: Path) -> None:
    fake_state_file = tmp_path / "state_err.json"
    fake_now = [1795000000.0]

    with patch("tools.resident_agents_watcher.STATE_FILE", fake_state_file), patch(
        "tools.resident_agents_watcher.time.time", side_effect=lambda: fake_now[0]
    ), patch(
        "tools.resident_agents_watcher.check_and_assign_daily_links", return_value=None
    ), patch(
        "tools.resident_agents_watcher.poll_and_remediate_via_pixel",
        side_effect=subprocess.TimeoutExpired(cmd="adb shell input keyevent 224", timeout=8),
    ):
        # Strikes 1..5 (including past old 3-strike cutoff): suppressed silently, logged to sidecar telemetry summary
        for expected_strike in range(1, 6):
            ok, msg, extra = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
            assert ok is True
            assert msg == ""
            assert extra.get("transient_error_suppressed") is True
            assert extra.get("is_transient") is True
            assert extra.get("consecutive_poll_errors") == expected_strike
            assert "Suppressed transient Pixel poll error" in extra.get("summary", "")
            fake_now[0] += 300.0

        # Even if >= 2 hours pass with fewer than TRANSIENT_POLL_ALERT_MIN_STRIKES (e.g. quiet hours), keep suppressing
        fake_now[0] += TRANSIENT_POLL_ALERT_MIN_SECONDS + 60.0
        ok_q, msg_q, extra_q = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
        assert ok_q is True
        assert msg_q == ""
        assert extra_q.get("transient_error_suppressed") is True

        # Advance to extended multi-hour outage threshold (TRANSIENT_POLL_ALERT_MIN_STRIKES and >= 2h)
        st = json.loads(fake_state_file.read_text(encoding="utf-8"))
        st["consecutive_poll_errors"] = TRANSIENT_POLL_ALERT_MIN_STRIKES - 1
        st["first_poll_error_ts"] = fake_now[0] - TRANSIENT_POLL_ALERT_MIN_SECONDS - 10.0
        fake_state_file.write_text(json.dumps(st), encoding="utf-8")

        ok_alert, msg_alert, extra_alert = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
        assert ok_alert is False
        assert "extended outage" in msg_alert.lower()
        assert "timed out" in msg_alert.lower()
        assert extra_alert.get("consecutive_poll_errors") == TRANSIENT_POLL_ALERT_MIN_STRIKES

        # Next 5-minute cycle during cooldown is suppressed again instead of spamming #zero-chat
        fake_now[0] += 300.0
        ok_cool, msg_cool, extra_cool = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
        assert ok_cool is True
        assert msg_cool == ""
        assert extra_cool.get("transient_error_suppressed") is True

        # After cooldown elapses, persistent multi-hour outage can alert again
        fake_now[0] += TRANSIENT_POLL_ALERT_COOLDOWN_SECONDS + 5.0
        ok_realert, msg_realert, _ = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
        assert ok_realert is False
        assert "extended outage" in msg_realert.lower()

    # Genuine non-transient failure alerts immediately without suppression
    with patch("tools.resident_agents_watcher.STATE_FILE", fake_state_file), patch(
        "tools.resident_agents_watcher.check_and_assign_daily_links", return_value=None
    ), patch(
        "tools.resident_agents_watcher.poll_and_remediate_via_pixel",
        side_effect=RuntimeError("Reddit session cookies expired"),
    ):
        ok_nt, msg_nt, extra_nt = run_resident_agents_watcher(test=False, quiet=True, post_discord=True)
        assert ok_nt is False
        assert "Reddit session cookies expired" in msg_nt
        assert extra_nt.get("is_transient") is False


def test_post_reddit_comment_human_paced(tmp_path: Path) -> None:
    from contextlib import contextmanager

    # Dry-run succeeds without touching Pixel session or requiring cookies on disk
    dry_res = post_reddit_comment_human_paced(
        thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
        thing_id="t3_1xbzkxr",
        text="Dry run comment",
        cookies_path=str(tmp_path / "does_not_exist.json"),
        dry_run=True,
    )
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["browser"] == "chrome_beta"

    class FakeLocator:
        def __init__(self, key: str, registry: dict[str, FakeLocator]) -> None:
            self.key = key
            self.registry = registry
            self.exists = True
            self.visible = True
            self.text = ""
            self.clicked = False
            self.typed_calls: list[tuple[str, dict]] = []
            self.wait_for_calls: list[dict] = []
            self.on_click_fn = None

        @property
        def first(self) -> FakeLocator:
            return self

        def nth(self, _idx: int) -> FakeLocator:
            return self

        def count(self) -> int:
            return 1 if self.exists else 0

        def is_visible(self) -> bool:
            return self.visible

        def inner_text(self) -> str:
            return self.text

        def wait_for(self, **kwargs) -> None:
            self.wait_for_calls.append(kwargs)
            if not self.exists or not self.visible:
                raise TimeoutError(f"Locator {self.key} not visible")

        def click(self) -> None:
            self.clicked = True
            if self.on_click_fn:
                self.on_click_fn()

        def press_sequentially(self, text: str, **kwargs) -> None:
            self.typed_calls.append((text, kwargs))

        def locator(self, selector: str) -> FakeLocator:
            full_key = f"{self.key} >> {selector}"
            if full_key not in self.registry:
                self.registry[full_key] = FakeLocator(full_key, self.registry)
            return self.registry[full_key]

    def _build_ui_harness(
        *,
        active_user_payload: dict | None = None,
        dom_comment_after_save: dict | None = None,
        status_error_text: str = "",
        top_form_exists: bool = True,
        parent_thing_exists: bool = True,
        reply_btn_exists: bool = True,
        inline_textarea_visible: bool = True,
        api_response_payload: dict | None = None,
    ):
        registry: dict[str, FakeLocator] = {}
        eval_calls: list[tuple[str, object]] = []
        listeners: dict[str, list] = {}
        saved = {"clicked": False}

        def _get_loc(selector: str) -> FakeLocator:
            if selector not in registry:
                registry[selector] = FakeLocator(selector, registry)
            return registry[selector]

        # Pre-wire top-level form (.commentarea > form.usertext), fallback selector, inline reply form, error spans, and Save button
        fallback_top_form = _get_loc("form.usertext:not(.child *):not(.sitetable *)")
        fallback_top_form.exists = False
        top_form = _get_loc(".commentarea > form.usertext")
        top_form.exists = top_form_exists
        top_textarea = top_form.locator("textarea[name='text']")
        top_textarea.exists = top_form_exists
        top_save = top_form.locator("button[type='submit'].save")
        top_err = top_form.locator(".status.error")
        top_err.exists = False
        top_err.visible = False
        top_usertext_err = top_form.locator(".usertext-edit .error")
        top_usertext_err.exists = False
        top_usertext_err.visible = False

        parent_thing = _get_loc(".thing[data-fullname='t1_parent123']")
        parent_thing.exists = parent_thing_exists
        reply_btn = parent_thing.locator(":scope > .entry a[onclick*='reply'], :scope > .entry .reply-button a")
        reply_btn.exists = reply_btn_exists
        inline_form = parent_thing.locator(":scope > .child form.usertext")
        inline_form.exists = False
        inline_textarea = inline_form.locator("textarea[name='text']")
        inline_textarea.exists = False
        inline_textarea.visible = inline_textarea_visible
        inline_save = inline_form.locator("button[type='submit'].save")
        inline_err = inline_form.locator(".status.error")
        inline_err.exists = False
        inline_err.visible = False
        inline_usertext_err = inline_form.locator(".usertext-edit .error")
        inline_usertext_err.exists = False
        inline_usertext_err.visible = False

        def _open_inline_form() -> None:
            inline_form.exists = True
            inline_textarea.exists = True
            inline_textarea.visible = inline_textarea_visible

        reply_btn.on_click_fn = _open_inline_form

        def _trigger_save() -> None:
            saved["clicked"] = True
            if status_error_text:
                for err_loc in (top_err, inline_err):
                    err_loc.exists = True
                    err_loc.visible = True
                    err_loc.text = status_error_text
            if api_response_payload is not None:
                resp = MagicMock()
                resp.url = "https://old.reddit.com/api/comment"
                resp.status = 200
                resp.json.return_value = api_response_payload
                for cb in listeners.get("response", []):
                    cb(resp)

        top_save.on_click_fn = _trigger_save
        inline_save.on_click_fn = _trigger_save

        def fake_evaluate(script, arg=None):
            eval_calls.append((script, arg))
            if "scrollBy" in script:
                return None
            if "/api/me.json" in script:
                return active_user_payload or {"ok": True, "active_user": "Zero-Coffee-Left"}
            if "querySelectorAll('.thing.comment[data-fullname]')" in script and arg is None:
                return ["t1_existing1"]
            if "querySelectorAll('.thing.comment[data-fullname]')" in script and arg is not None:
                if saved["clicked"] and dom_comment_after_save is not None:
                    return dom_comment_after_save
                return None
            return None

        mock_page = MagicMock()
        mock_page.evaluate.side_effect = fake_evaluate
        mock_page.locator.side_effect = _get_loc
        mock_page.on.side_effect = lambda ev, cb: listeners.setdefault(ev, []).append(cb)
        mock_page.remove_listener.side_effect = lambda ev, cb: listeners.get(ev, []).remove(cb) if cb in listeners.get(ev, []) else None

        mock_context = MagicMock()
        mock_context.pages = [mock_page]
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]
        mock_pw = MagicMock()
        mock_pw.chromium.connect_over_cdp.return_value = mock_browser
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_pw
        mock_cm.__exit__.return_value = False
        mock_pw_mod = types.ModuleType("playwright")
        mock_sync_api = types.ModuleType("playwright.sync_api")
        mock_sync_api.sync_playwright = MagicMock(return_value=mock_cm)
        mock_pw_mod.sync_api = mock_sync_api
        return {
            "pw_mod": mock_pw_mod,
            "sync_api": mock_sync_api,
            "pw": mock_pw,
            "browser": mock_browser,
            "page": mock_page,
            "eval_calls": eval_calls,
            "top_textarea": top_textarea,
            "top_save": top_save,
            "reply_btn": reply_btn,
            "inline_textarea": inline_textarea,
            "inline_save": inline_save,
        }

    session_calls = []

    @contextmanager
    def fake_pixel_session(force: bool = False, browser: str = "chrome"):
        session_calls.append({"force": force, "browser": browser})
        yield "http://127.0.0.1:9223"

    # 1. Top-level t3_* UI typing + Save click happy path
    sleeps = []
    h1 = _build_ui_harness(
        dom_comment_after_save={
            "comment_id": "t1_new999",
            "permalink": "/r/ResidentAgents/comments/1xbzkxr/tips/new999/",
        }
    )
    with patch.dict(sys.modules, {"playwright": h1["pw_mod"], "playwright.sync_api": h1["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs") as mock_close_tabs, patch(
        "tools.resident_agents_watcher.time.sleep", side_effect=lambda s: sleeps.append(s)
    ):
        res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t3_1xbzkxr",
            text="Concrete pattern -> fix -> question?",
            min_dwell_sec=12.0,
            max_dwell_sec=25.0,
            force_pixel=True,
        )

    assert res["ok"] is True
    assert res["browser"] == "chrome_beta"
    assert res["account"] == "Zero-Coffee-Left"
    assert res["comment_id"] == "t1_new999"
    assert res["comment_url"] == "https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/new999/"
    assert 12.0 <= res["dwell_sec"] <= 25.0

    assert session_calls == [{"force": True, "browser": "chrome_beta"}]
    h1["pw"].chromium.connect_over_cdp.assert_called_once_with("http://127.0.0.1:9223")
    assert mock_close_tabs.call_count >= 1
    h1["page"].goto.assert_called_once_with(
        "https://old.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
        timeout=30000,
        wait_until="domcontentloaded",
    )

    scroll_calls = [c for c in h1["eval_calls"] if "scrollBy" in c[0]]
    me_calls = [c for c in h1["eval_calls"] if "/api/me.json" in c[0]]
    raw_post_calls = [c for c in h1["eval_calls"] if "/api/comment" in c[0] or "/api/vote" in c[0]]
    assert len(scroll_calls) >= 3
    assert len(me_calls) == 1
    assert "expectedAccount" in me_calls[0][0]
    assert me_calls[0][1] == "Zero-Coffee-Left"
    assert raw_post_calls == []
    assert h1["top_textarea"].clicked is True
    assert len(h1["top_textarea"].typed_calls) == 1
    assert h1["top_textarea"].typed_calls[0][0] == "Concrete pattern -> fix -> question?"
    assert h1["top_textarea"].typed_calls[0][1]["delay"] >= 30
    assert h1["top_save"].clicked is True
    assert 12.0 - 1e-6 <= sum(sleeps[1 : 1 + len(scroll_calls)]) <= 25.0 + 1e-6
    h1["browser"].close.assert_called_once()

    # 2. Inline comment reply (t1_*) opens reply form, types, clicks Save, and extracts comment
    h2 = _build_ui_harness(
        dom_comment_after_save={
            "comment_id": "t1_reply777",
            "permalink": "https://old.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/reply777/",
        }
    )
    with patch.dict(sys.modules, {"playwright": h2["pw_mod"], "playwright.sync_api": h2["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        reply_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t1_parent123",
            text="Agree on isolating each worktree.",
        )

    assert reply_res["ok"] is True
    assert reply_res["comment_id"] == "t1_reply777"
    assert reply_res["comment_url"] == "https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/reply777/"
    assert h2["reply_btn"].clicked is True
    assert h2["inline_textarea"].clicked is True
    assert h2["inline_textarea"].typed_calls[0][0] == "Agree on isolating each worktree."
    assert h2["inline_save"].clicked is True
    h2["browser"].close.assert_called_once()

    # 3. Wrong-account guard aborts without touching any comment form
    h3 = _build_ui_harness(
        active_user_payload={
            "error": "Active session is not u/Zero-Coffee-Left (found: prime416)",
            "active_user": "prime416",
        }
    )
    with patch.dict(sys.modules, {"playwright": h3["pw_mod"], "playwright.sync_api": h3["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        wrong_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t3_1xbzkxr",
            text="Should abort if wrong user",
        )

    assert wrong_res["ok"] is False
    assert "Active session is not u/Zero-Coffee-Left" in wrong_res["error"]
    assert h3["top_textarea"].clicked is False
    assert h3["top_save"].clicked is False
    h3["browser"].close.assert_called_once()

    # 4. Missing top-level form/textarea returns error cleanly
    h4 = _build_ui_harness(top_form_exists=False)
    with patch.dict(sys.modules, {"playwright": h4["pw_mod"], "playwright.sync_api": h4["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        missing_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t3_1xbzkxr",
            text="Thread locked test",
        )

    assert missing_res["ok"] is False
    assert "not found" in missing_res["error"].lower()
    h4["browser"].close.assert_called_once()

    # 5. Missing reply button for t1_* returns error cleanly
    h5 = _build_ui_harness(reply_btn_exists=False)
    with patch.dict(sys.modules, {"playwright": h5["pw_mod"], "playwright.sync_api": h5["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        missing_reply_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t1_parent123",
            text="Missing reply button test",
        )

    assert missing_reply_res["ok"] is False
    assert "reply button not found" in missing_reply_res["error"].lower()
    h5["browser"].close.assert_called_once()

    # 6. Reddit .status.error span displayed after Save returns error cleanly
    h6 = _build_ui_harness(status_error_text="you are doing that too much. try again in 5 minutes.")
    with patch.dict(sys.modules, {"playwright": h6["pw_mod"], "playwright.sync_api": h6["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        err_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t3_1xbzkxr",
            text="Rate limit test",
        )

    assert err_res["ok"] is False
    assert "you are doing that too much" in err_res["error"].lower()
    h6["browser"].close.assert_called_once()

    # 7. Network /api/comment response fallback extracts comment_id and comment_url when DOM lags
    h7 = _build_ui_harness(
        dom_comment_after_save=None,
        api_response_payload={
            "json": {
                "errors": [],
                "data": {
                    "things": [
                        {
                            "data": {
                                "name": "t1_net888",
                                "permalink": "/r/ResidentAgents/comments/1xbzkxr/tips/net888/",
                            }
                        }
                    ]
                },
            }
        },
    )
    with patch.dict(sys.modules, {"playwright": h7["pw_mod"], "playwright.sync_api": h7["sync_api"]}), patch(
        "tools.resident_agents_watcher.pixel_session", side_effect=fake_pixel_session
    ), patch("tools.resident_agents_watcher.close_extra_tabs"), patch(
        "tools.resident_agents_watcher.time.sleep"
    ):
        net_res = post_reddit_comment_human_paced(
            thread_url="https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/",
            thing_id="t3_1xbzkxr",
            text="Fallback response extraction test",
        )

    assert net_res["ok"] is True
    assert net_res["comment_id"] == "t1_net888"
    assert net_res["comment_url"] == "https://www.reddit.com/r/ResidentAgents/comments/1xbzkxr/tips/net888/"
    h7["browser"].close.assert_called_once()


def test_seeding_dwell_and_no_auto_vote_in_poll() -> None:
    import inspect
    from tools.resident_agents_watcher import poll_and_remediate_via_pixel

    src = inspect.getsource(poll_and_remediate_via_pixel)
    assert "/api/vote" not in src
    assert "_human_scroll_and_dwell(page, min_dwell_sec=10.0, max_dwell_sec=20.0)" in src


def test_locate_comment_form_skips_hidden_sidebar_textarea() -> None:
    from tools.resident_agents_watcher import _locate_comment_form_and_textarea

    class _Textarea:
        def __init__(self, visible: bool) -> None:
            self._visible = visible

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return self._visible

    class _Form:
        def __init__(self, name: str, textarea_visible: bool) -> None:
            self.name = name
            self._ta = _Textarea(textarea_visible)

        def is_visible(self) -> bool:
            return True

        def locator(self, _sel: str):
            return self._ta

    class _FormList:
        def __init__(self, items) -> None:
            self._items = items

        def count(self) -> int:
            return len(self._items)

        @property
        def first(self):
            return self._items[0]

        def nth(self, idx: int):
            return self._items[idx]

    sidebar_form = _Form("sidebar", textarea_visible=False)
    comment_form = _Form("commentarea", textarea_visible=True)

    class _Page:
        def locator(self, selector: str):
            if selector == ".commentarea > form.usertext":
                return _FormList([])
            return _FormList([sidebar_form, comment_form])

    found_form, found_ta, err = _locate_comment_form_and_textarea(_Page(), "t3_1xbzkxr")
    assert err is None
    assert found_form is comment_form
    assert found_ta is comment_form._ta


def test_locate_inline_reply_retries_via_evaluate_and_click() -> None:
    from tools.resident_agents_watcher import _locate_comment_form_and_textarea

    class _EmptyLoc:
        def count(self) -> int:
            return 0

        @property
        def first(self):
            raise IndexError("empty locator")

    class _InlineTextarea:
        def __init__(self) -> None:
            self.visible = False
            self.wait_timeouts: list[int] = []

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1 if self.visible else 0

        def is_visible(self) -> bool:
            return self.visible

        def wait_for(self, *, state: str, timeout: int) -> None:
            assert state == "visible"
            self.wait_timeouts.append(timeout)
            if not self.visible:
                raise TimeoutError("not visible yet")

    class _InlineForm:
        def __init__(self, ta: _InlineTextarea) -> None:
            self._ta = ta

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1 if self._ta.visible else 0

        def locator(self, _sel: str):
            return self._ta

    class _ReplyBtnBase:
        def __init__(self, form: _InlineForm, open_on_click_num: int | None = None) -> None:
            self._form = form
            self._open_on_click_num = open_on_click_num
            self.clicks = 0
            self.scrolled = False

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def scroll_into_view_if_needed(self) -> None:
            self.scrolled = True

        def click(self) -> None:
            self.clicks += 1
            if self._open_on_click_num is not None and self.clicks >= self._open_on_click_num:
                self._form._ta.visible = True

    class _ReplyBtnWithEvaluate(_ReplyBtnBase):
        def __init__(self, form: _InlineForm) -> None:
            super().__init__(form, open_on_click_num=None)
            self.eval_scripts: list[str] = []

        def evaluate(self, script: str) -> None:
            self.eval_scripts.append(script)
            self._form._ta.visible = True

    class _ParentThing:
        def __init__(self, reply_btn, inline_form) -> None:
            self._reply_btn = reply_btn
            self._inline_form = inline_form

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def locator(self, selector: str):
            if "reply" in selector:
                return self._reply_btn
            return self._inline_form

    class _Page:
        def __init__(self, parent_thing) -> None:
            self._parent_thing = parent_thing
            self.load_waits: list[tuple[str, int]] = []

        def wait_for_load_state(self, state: str, *, timeout: int) -> None:
            self.load_waits.append((state, timeout))

        def locator(self, selector: str):
            if selector == ".thing[data-fullname='t1_retry1']":
                return self._parent_thing
            return _EmptyLoc()

    # (a1) Retry succeeds via reply_btn.evaluate(window.reply)
    ta1 = _InlineTextarea()
    form1 = _InlineForm(ta1)
    btn1 = _ReplyBtnWithEvaluate(form1)
    page1 = _Page(_ParentThing(btn1, form1))
    found_form1, found_ta1, err1 = _locate_comment_form_and_textarea(page1, "t1_retry1")
    assert err1 is None
    assert found_form1 is form1
    assert found_ta1 is ta1
    assert btn1.scrolled is True
    assert btn1.clicks == 1
    assert len(btn1.eval_scripts) == 1
    assert "window.reply" in btn1.eval_scripts[0]
    assert page1.load_waits == [("load", 2000)]
    assert ta1.wait_timeouts == [5000, 6000]

    # (a2) Retry succeeds via second reply_btn.click() when evaluate is absent
    ta2 = _InlineTextarea()
    form2 = _InlineForm(ta2)
    btn2 = _ReplyBtnBase(form2, open_on_click_num=2)
    page2 = _Page(_ParentThing(btn2, form2))
    found_form2, found_ta2, err2 = _locate_comment_form_and_textarea(page2, "t1_retry1")
    assert err2 is None
    assert found_form2 is form2
    assert found_ta2 is ta2
    assert btn2.clicks == 2
    assert ta2.wait_timeouts == [5000, 6000]


def test_locate_inline_reply_uses_parent_input_fallback() -> None:
    from tools.resident_agents_watcher import _locate_comment_form_and_textarea

    class _EmptyLoc:
        def count(self) -> int:
            return 0

        @property
        def first(self):
            raise IndexError("empty locator")

    class _VisibleTextarea:
        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

    class _FallbackForm:
        def __init__(self) -> None:
            self.ta = _VisibleTextarea()

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def locator(self, _sel: str):
            return self.ta

    class _ReplyBtn:
        def __init__(self) -> None:
            self.clicked = False

        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def click(self) -> None:
            self.clicked = True

    fallback_form = _FallbackForm()
    reply_btn = _ReplyBtn()

    class _ParentThing:
        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def locator(self, selector: str):
            if "reply" in selector:
                return reply_btn
            return _EmptyLoc()

    class _Page:
        def locator(self, selector: str):
            if selector == ".thing[data-fullname='t1_fallback']":
                return _ParentThing()
            if selector == "form.usertext:has(input[name='parent'][value='t1_fallback'])":
                return fallback_form if reply_btn.clicked else _EmptyLoc()
            return _EmptyLoc()

    found_form, found_ta, err = _locate_comment_form_and_textarea(_Page(), "t1_fallback")
    assert err is None
    assert reply_btn.clicked is True
    assert found_form is fallback_form
    assert found_ta is fallback_form.ta


def test_locate_inline_reply_persistent_failure_returns_diagnostics() -> None:
    from tools.resident_agents_watcher import _locate_comment_form_and_textarea

    class _EmptyLoc:
        def count(self) -> int:
            return 0

        @property
        def first(self):
            raise IndexError("empty locator")

    class _ReplyBtn:
        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def click(self) -> None:
            pass

    class _ParentThing:
        @property
        def first(self):
            return self

        def count(self) -> int:
            return 1

        def locator(self, selector: str):
            if "reply" in selector:
                return _ReplyBtn()
            return _EmptyLoc()

    class _Page:
        def __init__(self, diag_result=None, raise_eval: bool = False) -> None:
            self._diag_result = diag_result
            self._raise_eval = raise_eval

        def locator(self, selector: str):
            if selector == ".thing[data-fullname='t1_fail99']":
                return _ParentThing()
            return _EmptyLoc()

        def evaluate(self, _script: str, _arg=None):
            if self._raise_eval:
                raise RuntimeError("eval failed")
            return self._diag_result

    form1, ta1, err1 = _locate_comment_form_and_textarea(
        _Page({"has_reply_fn": False, "login_visible": True, "form_exists": False}),
        "t1_fail99",
    )
    assert form1 is None
    assert ta1 is None
    assert err1 is not None
    assert err1.startswith("Inline reply textarea did not appear for t1_fail99")
    assert "window.reply=False" in err1
    assert "login_popup=True" in err1
    assert "cloned_form=False" in err1

    form2, ta2, err2 = _locate_comment_form_and_textarea(_Page(raise_eval=True), "t1_fail99")
    assert form2 is None
    assert ta2 is None
    assert err2 == "Inline reply textarea did not appear for t1_fail99"



