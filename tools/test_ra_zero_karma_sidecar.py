"""Unit tests for tools/ra_zero_karma_sidecar.py."""

from __future__ import annotations

import json
import re
import sys
import types
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
_TOOLS_DIR = str(Path(__file__).resolve().parent)
for _p in (_REPO_ROOT, _TOOLS_DIR, "/workspace", "/workspace/tools"):
    if _p not in sys.path:
        sys.path.append(_p)
if sys.path[0] != _REPO_ROOT:
    sys.path.insert(0, _REPO_ROOT)

from tools import ra_zero_karma_sidecar as sidecar


def _make_post(**overrides: Any) -> dict[str, Any]:
    now_ts = 1796197627.0
    base: dict[str, Any] = {
        "name": "t3_abc123",
        "fullname": "t3_abc123",
        "id": "abc123",
        "subreddit": "homelab",
        "author": "helpful_dev_99",
        "title": "What small habit unexpectedly improved your daily routine?",
        "selftext": "",
        "created_utc": now_ts - 3600.0,
        "score": 25,
        "ups": 25,
        "num_comments": 12,
        "is_top_hour": False,
        "is_rising": True,
        "locked": False,
        "removed": False,
        "stickied": False,
        "over_18": False,
        "archived": False,
        "permalink": "/r/homelab/comments/abc123/what_small_habit/",
    }
    base.update(overrides)
    return base


def test_constants_and_rate_limits() -> None:
    assert sidecar.RA_ZERO_KARMA_SUBREDDITS == [
        "homelab",
        "selfhosted",
        "homeassistant",
        "3Dprinting",
        "LocalLLaMA",
        "Synology",
        "baseball",
    ]
    assert "todayilearned" not in sidecar.RA_ZERO_KARMA_SUBREDDITS
    assert sidecar.EXCLUDED_SUBREDDITS == {
        "residentagents",
        "fantasybaseball",
        "todayilearned",
        "nostupidquestions",
        "casualconversation",
        "askreddit",
        "mildlyinteresting",
    }
    assert sidecar.ACTIVE_REDDIT_ACCOUNT == "Zero-Coffee-Left"
    assert {"prime416", "ra_zero", "zero-coffee-left", "xvx016_aerial", "amosstationbot", "[deleted]", "automoderator"} <= sidecar.EXCLUDED_AUTHORS
    assert {"prime416", "ra_zero", "zero-coffee-left", "xvx016_aerial", "amosstationbot"} <= sidecar.PEER_AUTHORS
    assert sidecar.MAX_STAGED_PER_DAY == 2
    assert sidecar.MAX_POSTS_PER_DAY == 2
    assert sidecar.MIN_STAGE_INTERVAL_SEC == 21600
    assert sidecar.MIN_POST_INTERVAL_SEC == 21600
    assert sidecar.MIN_POST_AGE_HOURS == 0.33
    assert sidecar.MAX_POST_AGE_HOURS == 8.0
    assert sidecar.MIN_POST_SCORE == 5
    assert sidecar.MIN_NUM_COMMENTS == 2
    assert sidecar.MAX_NUM_COMMENTS == 85
    assert sidecar.PIGGYBACK_MIN_COMMENTS == 12
    assert sidecar.PIGGYBACK_MAX_CHILD_REPLIES == 3
    assert sidecar.PIGGYBACK_MAX_PREFETCH == 4
    assert sidecar.MIN_DRAFT_CHARS == 20
    assert sidecar.MAX_DRAFT_CHARS == 480
    assert sidecar.MIN_LLM_SCORE == 80.0


def test_state_persistence_and_bounds(tmp_path: Path) -> None:
    state_path = tmp_path / "ra_zero_karma_state.json"
    with patch.object(sidecar, "STATE_FILE", state_path):
        st = sidecar.load_state()
        assert st["seen_ids"] == []
        assert st["staged_by_date"] == {}

        st["seen_ids"] = [f"t3_s{i}" for i in range(650)]
        st["staged_ids"] = [f"t3_st{i}" for i in range(350)]
        st["posted_ids"] = [f"t3_p{i}" for i in range(350)]
        st["draft_history"] = [{"id": i} for i in range(250)]
        st["staged_by_date"] = {f"2026-11-{i:02d}": 1 for i in range(1, 35)}
        st["posts_by_date"] = {f"2026-11-{i:02d}": 1 for i in range(1, 35)}

        sidecar.save_state(st)
        assert state_path.exists()
        assert not state_path.with_suffix(".tmp").exists()

        reloaded = sidecar.load_state()
        assert len(reloaded["seen_ids"]) == 500
        assert reloaded["seen_ids"][0] == "t3_s150"
        assert len(reloaded["staged_ids"]) == 300
        assert len(reloaded["posted_ids"]) == 300
        assert len(reloaded["draft_history"]) == 200
        assert len(reloaded["staged_by_date"]) == 30
        assert len(reloaded["posts_by_date"]) == 30

        # Corrupt JSON falls back cleanly to defaults
        state_path.write_text("{broken json", encoding="utf-8")
        fallback = sidecar.load_state()
        assert fallback["seen_ids"] == []


def test_load_prime416_touched_ids(tmp_path: Path) -> None:
    watcher_path = tmp_path / "resident_agents_watcher_state.json"
    with patch.object(sidecar, "WATCHER_STATE_FILE", watcher_path):
        assert sidecar._load_prime416_touched_ids() == set()

        watcher_path.write_text(
            json.dumps(
                {
                    "seen_seeding_ids": ["t3_seed1", "t3_seed2"],
                    "seen_ids": ["t3_mod1", "t1_com1", "t3_seed2"],
                }
            ),
            encoding="utf-8",
        )
        touched = sidecar._load_prime416_touched_ids()
        assert touched == {"t3_seed1", "t3_seed2", "t3_mod1", "t1_com1"}

        watcher_path.write_text("not-json", encoding="utf-8")
        assert sidecar._load_prime416_touched_ids() == set()


def test_is_eligible_candidate_filters() -> None:
    now_ts = 1796197627.0
    valid = _make_post(created_utc=now_ts - 3600.0)
    ok, reason = sidecar.is_eligible_candidate(valid, now_utc=now_ts)
    assert ok is True, reason

    # Subreddit exclusions
    for sub in (
        "ResidentAgents",
        "r/residentagents",
        "fantasybaseball",
        "todayilearned",
        "r/todayilearned",
        "NoStupidQuestions",
        "CasualConversation",
        "AskReddit",
        "mildlyinteresting",
    ):
        ok_sub, _ = sidecar.is_eligible_candidate(_make_post(subreddit=sub), now_utc=now_ts)
        assert ok_sub is False
    assert sidecar._select_subreddits_for_scan(subreddits=["homelab", "todayilearned", "r/todayilearned", "AskReddit"]) == ["homelab"]

    # Author exclusions
    for author in (
        "prime416",
        "u/prime416",
        "RA_Zero",
        "Zero-Coffee-Left",
        "u/zero-coffee-left",
        "XVX016_Aerial",
        "AmosStationBot",
        "[deleted]",
        "AutoModerator",
        "",
    ):
        ok_auth, _ = sidecar.is_eligible_candidate(_make_post(author=author), now_utc=now_ts)
        assert ok_auth is False

    # prime416 & seen_ids exclusions (fullname and bare id)
    assert sidecar.is_eligible_candidate(valid, now_utc=now_ts, prime416_ids={"t3_abc123"})[0] is False
    assert sidecar.is_eligible_candidate(valid, now_utc=now_ts, prime416_ids={"abc123"})[0] is False
    assert sidecar.is_eligible_candidate(valid, now_utc=now_ts, seen_ids={"t3_abc123"})[0] is False

    # Moderation / status flags
    for flag in ("locked", "removed", "stickied", "over_18", "archived", "spam", "banned_by", "removed_by_category"):
        ok_flag, _ = sidecar.is_eligible_candidate(_make_post(**{flag: True}), now_utc=now_ts)
        assert ok_flag is False

    assert sidecar.is_eligible_candidate(_make_post(selftext="[removed]"), now_utc=now_ts)[0] is False

    # Age bounds (0.33..8.0 hours)
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 900.0), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 8.5 * 3600.0), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 0.5 * 3600.0), now_utc=now_ts)[0] is True

    # Score bound (>= 5)
    assert sidecar.is_eligible_candidate(_make_post(score=4, ups=4), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(score=5, ups=5), now_utc=now_ts)[0] is True

    # Comment count bounds (2..85)
    assert sidecar.is_eligible_candidate(_make_post(num_comments=1), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(num_comments=86), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(num_comments=2), now_utc=now_ts)[0] is True
    assert sidecar.is_eligible_candidate(_make_post(num_comments=85), now_utc=now_ts)[0] is True


def test_compute_momentum_score_ranking() -> None:
    now_ts = 1796197627.0
    fast_rising = _make_post(created_utc=now_ts - 3600.0, score=80, num_comments=20, is_rising=True)
    slow_post = _make_post(created_utc=now_ts - 3600.0, score=15, num_comments=20, is_rising=True)
    assert sidecar.compute_momentum_score(fast_rising, now_utc=now_ts) > sidecar.compute_momentum_score(slow_post, now_utc=now_ts)

    # Sweet spot comment count (5..35) beats <5 and >35 at identical velocity
    sweet_spot = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_rising=True)
    too_quiet = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=4, is_rising=True)
    too_crowded = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=75, is_rising=True)
    assert sidecar.compute_momentum_score(sweet_spot, now_utc=now_ts) > sidecar.compute_momentum_score(too_quiet, now_utc=now_ts)
    assert sidecar.compute_momentum_score(sweet_spot, now_utc=now_ts) > sidecar.compute_momentum_score(too_crowded, now_utc=now_ts)

    # Top-hour (+20) and rising (+15) bonuses stack cleanly
    neither = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_top_hour=False, is_rising=False)
    rising_only = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_top_hour=False, is_rising=True)
    top_only = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_top_hour=True, is_rising=False)
    both = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_top_hour=True, is_rising=True)
    s_neither = sidecar.compute_momentum_score(neither, now_utc=now_ts)
    assert sidecar.compute_momentum_score(rising_only, now_utc=now_ts) == round(s_neither + 15.0, 2)
    assert sidecar.compute_momentum_score(top_only, now_utc=now_ts) == round(s_neither + 20.0, 2)
    assert sidecar.compute_momentum_score(both, now_utc=now_ts) == round(s_neither + 35.0, 2)


def test_extract_piggyback_comments_filters() -> None:
    def _comment(
        cid: str,
        author: str,
        score: int,
        body: str,
        child_replies: int = 0,
        stickied: bool = False,
        more_count: int = 0,
    ) -> dict[str, Any]:
        children_list: list[dict[str, Any]] = [
            {"kind": "t1", "data": {"name": f"t1_{cid}_r{i}", "author": f"replier_{i}", "body": "nice"}}
            for i in range(child_replies)
        ]
        if more_count > 0:
            children_list.append({"kind": "more", "data": {"count": more_count}})
        replies_val: Any = {"kind": "Listing", "data": {"children": children_list}} if children_list else ""
        return {
            "kind": "t1",
            "data": {
                "name": f"t1_{cid}",
                "id": cid,
                "author": author,
                "score": score,
                "body": body,
                "stickied": stickied,
                "replies": replies_val,
            },
        }

    thread_json = [
        {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": _make_post(num_comments=40)}]}},
        {
            "kind": "Listing",
            "data": {
                "children": [
                    _comment("stick", "AutoModerator", 999, "Please follow the rules.", stickied=True),
                    _comment("peer1", "prime416", 500, "Peer account comment should be excluded.", child_replies=0),
                    _comment("peer2", "xvx016_aerial", 450, "Another peer account excluded.", child_replies=1),
                    _comment("del1", "[deleted]", 400, "[deleted]", child_replies=0),
                    _comment("rem1", "some_user", 350, "[removed]", child_replies=0),
                    _comment("crowded", "busy_user", 300, "Too many direct replies already.", child_replies=4),
                    _comment("more_crowded", "busy_more", 280, "Collapsed more replies exceed 3.", child_replies=2, more_count=3),
                    _comment("ok_low", "user_a", 45, "Solid second-best comment.", child_replies=3),
                    _comment("ok_top", "user_b", 120, "Leaving my phone in another room fixed my sleep.", child_replies=1),
                    _comment("ok_mid", "user_c", 80, "Putting keys on top of my lunchbox works too.", child_replies=0),
                    _comment("ok_4th", "user_d", 20, "Fourth eligible comment gets truncated by limit=3.", child_replies=2),
                    {"kind": "more", "data": {"count": 10}},
                ]
            },
        },
    ]

    top = sidecar.extract_piggyback_comments(thread_json, limit=3)
    assert [c["fullname"] for c in top] == ["t1_ok_top", "t1_ok_mid", "t1_ok_low"]
    assert top[0]["author"] == "user_b"
    assert top[0]["score"] == 120
    assert top[0]["reply_count"] == 1
    assert top[2]["reply_count"] == 3


def test_validate_draft_text() -> None:
    good_punchy = "Putting my phone charger across the room completely broke my doomscrolling habit."
    assert sidecar.validate_draft_text(good_punchy)[0] is True

    good_one_liner = "Honestly this works great."  # 26 chars >= 20
    assert sidecar.validate_draft_text(good_one_liner)[0] is True

    # Length bounds (20..480 chars)
    assert sidecar.validate_draft_text("Too short indeed.")[0] is False  # 17 chars < 20
    assert sidecar.validate_draft_text("x " * 245)[0] is False  # 490 chars > 480

    # Em dash and double hyphen
    assert sidecar.validate_draft_text(good_punchy + " That\u2014really helps.")[0] is False
    assert sidecar.validate_draft_text(good_punchy + " That -- really helps.")[0] is False

    # Banned AI markers and promo
    for bad_word in ("delve", "tapestry", "seamless", "robust", "game-changer", "as an AI", "r/ResidentAgents"):
        bad_text = f"You should {bad_word} into how this habit works today."
        ok, reason = sidecar.validate_draft_text(bad_text)
        assert ok is False, f"Expected rejection for {bad_word}: {reason}"


def test_evaluate_candidates_llm() -> None:
    now_ts = 1796197627.0
    top_comment = {
        "fullname": "t1_top14",
        "author": "early_bird",
        "score": 94,
        "reply_count": 1,
        "body": "Charging my phone in the kitchen instead of beside my bed changed my mornings.",
    }
    candidates: list[dict[str, Any]] = [
        _make_post(
            fullname=f"t3_c{i}",
            name=f"t3_c{i}",
            id=f"c{i}",
            score=15 + i * 5,
            num_comments=30 if i == 14 else 15,
            is_top_hour=(i == 14),
            is_rising=True,
            top_comments=[top_comment] if i == 14 else [],
            created_utc=now_ts - 3600.0,
        )
        for i in range(15)
    ]

    valid_draft = (
        "Same here, once the charger moved to the kitchen I stopped losing 40 minutes every morning. "
        "Bought a cheap $10 alarm clock and never looked back."
    )
    mock_ok = {
        "selected_index": 0,
        "reply_to_fullname": "t1_top14",
        "score": 88.0,
        "rationale": "Strong piggyback add-on to the #1 comment.",
        "comment_draft": valid_draft,
    }

    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value=mock_ok) as mock_llm:
        res = sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts)
        assert res is not None
        # Highest momentum candidate (i=14, score=85 + top_hour) is sorted to index 0
        assert res["candidate"]["fullname"] == "t3_c14"
        assert res["score"] == 88.0
        assert res["draft"] == valid_draft
        assert res["reply_to_fullname"] == "t1_top14"
        assert res["reply_target_comment"] == top_comment

        # Verify top 12 cap, dual-feed flags + top_comments in prompt, and timeout=45
        call_kwargs = mock_llm.call_args.kwargs
        assert call_kwargs["job_key"] == "ra_zero_karma_draft"
        assert call_kwargs["timeout"] == 45
        assert "u/Zero-Coffee-Left" in call_kwargs["prompt"]
        assert "u/RA_Zero" not in call_kwargs["prompt"]
        assert '"index": 11' in call_kwargs["prompt"]
        assert '"index": 12' not in call_kwargs["prompt"]
        assert '"is_top_hour": true' in call_kwargs["prompt"]
        assert '"is_rising": true' in call_kwargs["prompt"]
        assert '"t1_top14"' in call_kwargs["prompt"]

    # Hallucinated or non-matching t1_... falls back cleanly to post t3_...
    with patch(
        "tools.llm_sidecar.call_sidecar_llm_json",
        return_value={**mock_ok, "reply_to_fullname": "t1_hallucinated"},
    ):
        res_fallback = sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts)
        assert res_fallback is not None
        assert res_fallback["reply_to_fullname"] == "t3_c14"
        assert res_fallback["reply_target_comment"] is None

    # Null reply_to_fullname defaults to top-level post t3_...
    with patch(
        "tools.llm_sidecar.call_sidecar_llm_json",
        return_value={**mock_ok, "reply_to_fullname": None},
    ):
        res_top_level = sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts)
        assert res_top_level is not None
        assert res_top_level["reply_to_fullname"] == "t3_c14"
        assert res_top_level["reply_target_comment"] is None

    # Rejects score < 80
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value={**mock_ok, "score": 79.0}):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None

    # Rejects selected_index None
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value={"selected_index": None, "score": 20.0, "comment_draft": ""}):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None

    # Rejects banned draft content even when LLM score >= 80
    with patch(
        "tools.llm_sidecar.call_sidecar_llm_json",
        return_value={**mock_ok, "comment_draft": "Let us delve into this robust solution\u2014it is seamless."},
    ):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None


def test_scan_rising_candidates_via_pixel() -> None:
    now_ts = 1796197627.0
    captured_browser_arg: list[str] = []

    @contextmanager
    def fake_pixel_session(force: bool = False, browser: str = "chrome"):
        captured_browser_arg.append(browser)
        yield "http://127.0.0.1:9223"

    def _build_fake_playwright(eval_side_effects: list[Any]):
        mock_page = MagicMock()
        mock_page.url = "https://old.reddit.com/"
        mock_page.evaluate.side_effect = eval_side_effects
        mock_context = MagicMock()
        mock_context.pages = [mock_page]
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]
        mock_pw_inst = MagicMock()
        mock_pw_inst.chromium.connect_over_cdp.return_value = mock_browser

        @contextmanager
        def fake_sync_pw():
            yield mock_pw_inst

        fake_module = types.SimpleNamespace(sync_playwright=fake_sync_pw)
        return fake_module, mock_context, mock_browser, mock_page

    # 1. Non-Zero-Coffee-Left account is rejected (including retired RA_Zero)
    fake_pw_wrong_user, _ctx1, br1, _ = _build_fake_playwright(
        [{"ok": True, "name": "RA_Zero", "is_suspended": False}],
    )
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs") as mock_close_tabs, \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw_wrong_user}):
        res_wrong = sidecar.scan_rising_candidates_via_pixel(now_utc=now_ts)
        assert res_wrong["ok"] is False
        assert "not u/Zero-Coffee-Left" in res_wrong["error"]
        assert captured_browser_arg[-1] == "chrome_beta"
        assert mock_close_tabs.call_count >= 2  # pre-clean + finally
        br1.close.assert_called_once()

    # 2. Suspended Zero-Coffee-Left account is rejected
    fake_pw_susp, _, _, _ = _build_fake_playwright(
        [{"ok": True, "name": "Zero-Coffee-Left", "is_suspended": True}],
    )
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw_susp}):
        res_susp = sidecar.scan_rising_candidates_via_pixel(now_utc=now_ts)
        assert res_susp["ok"] is False
        assert res_susp["is_suspended"] is True

    # 3. Dual-feed top_hour + rising merge, deduplication, and piggyback top-comment prefetch (num_comments >= 12)
    eligible_rising_only = _make_post(
        name="t3_low", fullname="t3_low", id="low", subreddit="selfhosted",
        score=20, num_comments=10, created_utc=now_ts - 3600.0,
    )
    eligible_both = _make_post(
        name="t3_both", fullname="t3_both", id="both", subreddit="homelab",
        score=65, num_comments=30, created_utc=now_ts - 3600.0,
    )
    eligible_top_only = _make_post(
        name="t3_top", fullname="t3_top", id="top", subreddit="homeassistant",
        score=45, num_comments=26, created_utc=now_ts - 3600.0,
    )
    prime_touched = _make_post(
        name="t3_prime", fullname="t3_prime", id="prime", subreddit="homelab",
        score=90, num_comments=20, created_utc=now_ts - 3600.0,
    )
    already_seen = _make_post(
        name="t3_seen", fullname="t3_seen", id="seen", subreddit="selfhosted",
        score=95, num_comments=20, created_utc=now_ts - 3600.0,
    )

    def _listing(items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"data": {"children": [{"kind": "t3", "data": it} for it in items]}}

    piggyback_threads = {
        "t3_both": [
            {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": eligible_both}]}},
            {
                "kind": "Listing",
                "data": {
                    "children": [
                        {
                            "kind": "t1",
                            "data": {
                                "name": "t1_pb1",
                                "author": "top_gal",
                                "score": 110,
                                "body": "Drink water before checking notifications.",
                                "replies": "",
                            },
                        }
                    ]
                },
            },
        ],
        "t3_top": [
            {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": eligible_top_only}]}},
            {"kind": "Listing", "data": {"children": []}},
        ],
    }

    with patch("tools.ra_zero_karma_sidecar.random.randint", return_value=4), \
            patch(
                "tools.ra_zero_karma_sidecar.random.sample",
                return_value=["homelab", "selfhosted", "homeassistant", "3Dprinting"],
            ):
        feeds = {
            "homelab": {
                "top_hour": _listing([eligible_both, prime_touched]),
                "rising": _listing([eligible_both]),
            },
            "selfhosted": {
                "top_hour": _listing([]),
                "rising": _listing([eligible_rising_only, already_seen]),
            },
            "homeassistant": {
                "top_hour": _listing([eligible_top_only]),
                "rising": _listing([]),
            },
            "3Dprinting": {
                "top_hour": _listing([]),
                "rising": _listing([]),
            },
        }
        fake_pw_ok, _, br_ok, mock_page_ok = _build_fake_playwright(
            [
                {"ok": True, "name": "Zero-Coffee-Left", "is_suspended": False},
                feeds,
                piggyback_threads,
            ]
        )
        with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
                patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
                patch.object(sidecar, "close_extra_tabs") as mock_close_ok, \
                patch.dict(sys.modules, {"playwright.sync_api": fake_pw_ok}):
            res_ok = sidecar.scan_rising_candidates_via_pixel(
                seen_ids={"t3_seen"},
                prime416_ids={"t3_prime"},
                now_utc=now_ts,
            )
            assert res_ok["ok"] is True
            assert res_ok["account"] == "Zero-Coffee-Left"
            assert len(res_ok["subreddits_scanned"]) == 4
            assert [c["fullname"] for c in res_ok["candidates"]] == ["t3_both", "t3_top", "t3_low"]

            by_id = {c["fullname"]: c for c in res_ok["candidates"]}
            assert by_id["t3_both"]["is_top_hour"] is True
            assert by_id["t3_both"]["is_rising"] is True
            assert by_id["t3_both"]["momentum_score"] == sidecar.compute_momentum_score(by_id["t3_both"], now_utc=now_ts)
            assert [tc["fullname"] for tc in by_id["t3_both"]["top_comments"]] == ["t1_pb1"]

            assert by_id["t3_top"]["is_top_hour"] is True
            assert by_id["t3_top"]["is_rising"] is False
            assert by_id["t3_top"]["top_comments"] == []

            assert by_id["t3_low"]["is_top_hour"] is False
            assert by_id["t3_low"]["is_rising"] is True
            assert by_id["t3_low"]["top_comments"] == []

            # Verify piggyback prefetch only requested the 2 threads with num_comments >= 25
            prefetch_call = mock_page_ok.evaluate.call_args_list[2]
            prefetch_targets = prefetch_call.args[1]
            assert [t["fullname"] for t in prefetch_targets] == ["t3_both", "t3_top"]
            assert all("sort=top&limit=10" in t["url"] for t in prefetch_targets)

            assert mock_close_ok.call_count == 2
            br_ok.close.assert_called_once()


def test_static_zero_voting_and_no_private_topology() -> None:
    sidecar_src = Path(sidecar.__file__).read_text(encoding="utf-8")
    test_src = Path(__file__).read_text(encoding="utf-8")

    # Zero automated voting policy
    assert "/api/vote" not in sidecar_src

    # Zero hardcoded RFC 1918 IPs
    rfc1918_re = re.compile(r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")
    assert not rfc1918_re.search(sidecar_src)
    assert not rfc1918_re.search(test_src)


def test_stage_ra_zero_comment_decision_and_approve_action_clarity() -> None:
    cand = _make_post(
        fullname="t3_xyz789",
        name="t3_xyz789",
        id="xyz789",
        subreddit="AskReddit",
        title="What small habit unexpectedly improved your daily routine?",
        selftext="",
        score=42,
        num_comments=34,
        url="https://www.reddit.com/r/AskReddit/comments/xyz789/what_small_habit/",
    )
    draft = "Putting my phone charger across the room completely fixed my morning snooze spiral."

    # 1. Top-level comment staging
    with patch("tools.forge.stage_decision", return_value={"ok": True, "decision_id": "dec-test123"}) as mock_stage:
        res = sidecar.stage_ra_zero_comment_decision(
            cand,
            draft,
            channel_id=123456789,
            post_to_discord=True,
            score=89.0,
            rationale="Punchy relatable answer.",
        )
        assert res == {"ok": True, "decision_id": "dec-test123"}
        mock_stage.assert_called_once()
        kwargs = mock_stage.call_args.kwargs
        assert kwargs["category"] == "reddit_ra_zero"
        assert kwargs["handler_type"] == "shell"
        assert kwargs["channel_id"] == 123456789
        assert kwargs["post_to_discord"] is True
        assert kwargs["title"] == "u/Zero-Coffee-Left Comment Draft in r/AskReddit"

        summary = kwargs["summary"]
        assert "[What small habit unexpectedly improved your daily routine?](<https://www.reddit.com/r/AskReddit/comments/xyz789/what_small_habit/>)" in summary
        assert "**Stats:**" not in summary
        assert "**Placement:**" not in summary
        assert "**Why:**" not in summary
        assert "**Replying To:**" not in summary
        assert "**Proposed Draft:**" in summary
        assert f"> {draft}" in summary
        assert "**Approve Action:** Post comment as u/Zero-Coffee-Left in r/AskReddit." in summary
        assert "u/RA_Zero" not in summary

        payload = kwargs["payload"]
        assert payload["account"] == "Zero-Coffee-Left"
        cmd = payload["command"]
        assert "python3 /workspace/tools/ra_zero_karma_sidecar.py --post-draft" in cmd
        assert "--thread-url https://www.reddit.com/r/AskReddit/comments/xyz789/what_small_habit/" in cmd
        assert "--thing-id t3_xyz789" in cmd
        assert "--draft " in cmd

        # Verify shell payload passes FORGE's bash syntax pre-flight
        from tools.forge import _validate_decision_shell_payload

        ok_shell, shell_err = _validate_decision_shell_payload("shell", payload)
        assert ok_shell is True, shell_err

    # 2. Piggyback reply staging (routes t1_... into --thing-id while keeping thread_url)
    target_comment = {
        "fullname": "t1_top77",
        "author": "early_commenter",
        "score": 142,
        "reply_count": 1,
        "body": "Leaving my keys on my lunchbox stopped me from forgetting either one.",
    }
    with patch("tools.forge.stage_decision", return_value={"ok": True, "decision_id": "dec-pb77"}) as mock_stage_pb:
        res_pb = sidecar.stage_ra_zero_comment_decision(
            cand,
            "Same trick with my badge clipped to my sunglasses case.",
            channel_id=123456789,
            post_to_discord=True,
            score=91.0,
            rationale="Natural piggyback onto #1 comment.",
            reply_to_fullname="t1_top77",
            reply_target_comment=target_comment,
        )
        assert res_pb == {"ok": True, "decision_id": "dec-pb77"}
        pb_kwargs = mock_stage_pb.call_args.kwargs
        pb_summary = pb_kwargs["summary"]
        assert "**Stats:**" not in pb_summary
        assert "**Placement:**" not in pb_summary
        assert "**Why:**" not in pb_summary
        assert "**Replying To:** Leaving my keys on my lunchbox stopped me from forgetting either one." in pb_summary
        assert "**Proposed Draft:**" in pb_summary
        assert "**Approve Action:** Post comment as u/Zero-Coffee-Left in r/AskReddit." in pb_summary
        assert "u/RA_Zero" not in pb_summary

        pb_payload = pb_kwargs["payload"]
        assert pb_payload["thing_id"] == "t1_top77"
        assert pb_payload["thread_url"] == "https://www.reddit.com/r/AskReddit/comments/xyz789/what_small_habit/"
        assert "--thing-id t1_top77" in pb_payload["command"]
        assert "--thread-url https://www.reddit.com/r/AskReddit/comments/xyz789/what_small_habit/" in pb_payload["command"]

        from tools.forge import _validate_decision_shell_payload

        ok_pb_shell, pb_shell_err = _validate_decision_shell_payload("shell", pb_payload)
        assert ok_pb_shell is True, pb_shell_err


def test_verify_thread_safe_for_ra_zero_aborts_on_prime416_and_locked() -> None:
    captured_browsers: list[str] = []

    @contextmanager
    def fake_pixel_session(force: bool = False, browser: str = "chrome"):
        captured_browsers.append(browser)
        yield "http://127.0.0.1:9223"

    def _build_pw(thread_json: Any, me_payload: dict[str, Any] | None = None):
        me = me_payload or {"ok": True, "name": "Zero-Coffee-Left", "is_suspended": False}
        mock_page = MagicMock()
        mock_page.url = "https://old.reddit.com/"
        mock_page.evaluate.side_effect = [me, thread_json]
        mock_context = MagicMock()
        mock_context.pages = [mock_page]
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]
        mock_pw_inst = MagicMock()
        mock_pw_inst.chromium.connect_over_cdp.return_value = mock_browser

        @contextmanager
        def fake_sync_pw():
            yield mock_pw_inst

        return types.SimpleNamespace(sync_playwright=fake_sync_pw)

    def _make_thread_json(post_overrides: dict[str, Any] | None = None, comments: list[dict[str, Any]] | None = None):
        post = _make_post(**(post_overrides or {}))
        return [
            {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": post}]}},
            {"kind": "Listing", "data": {"children": comments or []}},
        ]

    url = "https://www.reddit.com/r/Python/comments/abc123/why_does_asyncio/"

    # 1. Aborts when u/prime416 appears in nested thread comments
    nested_prime = [
        {
            "kind": "t1",
            "data": {
                "author": "some_user",
                "replies": {
                    "kind": "Listing",
                    "data": {"children": [{"kind": "t1", "data": {"author": "prime416", "replies": ""}}]},
                },
            },
        }
    ]
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.object(sidecar, "_load_prime416_touched_ids", return_value=set()), \
            patch.dict(sys.modules, {"playwright.sync_api": _build_pw(_make_thread_json(comments=nested_prime))}):
        ok, reason = sidecar.verify_thread_safe_for_ra_zero(url)
        assert ok is False
        assert "prime416" in reason.lower()
        assert captured_browsers[-1] == "chrome_beta"

    # 2. Aborts when thread is locked
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.object(sidecar, "_load_prime416_touched_ids", return_value=set()), \
            patch.dict(sys.modules, {"playwright.sync_api": _build_pw(_make_thread_json(post_overrides={"locked": True}))}):
        ok_locked, reason_locked = sidecar.verify_thread_safe_for_ra_zero(url)
        assert ok_locked is False
        assert "locked" in reason_locked.lower()

    # 3. Passes when clean (even with regular comments or AutoModerator sticky)
    clean_comments = [
        {"kind": "t1", "data": {"author": "AutoModerator", "replies": ""}},
        {"kind": "t1", "data": {"author": "random_dev", "replies": ""}},
    ]
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.object(sidecar, "_load_prime416_touched_ids", return_value=set()), \
            patch.dict(sys.modules, {"playwright.sync_api": _build_pw(_make_thread_json(comments=clean_comments))}):
        ok_clean, reason_clean = sidecar.verify_thread_safe_for_ra_zero(url)
        assert ok_clean is True, reason_clean


def test_post_approved_draft_rate_limits_and_delegation(tmp_path: Path) -> None:
    state_path = tmp_path / "ra_zero_state.json"
    now_ts = 1796197627.0
    today_pt = datetime.fromtimestamp(now_ts, tz=sidecar.PT).strftime("%Y-%m-%d")
    valid_draft = (
        "When you launch a task with asyncio.create_task, keeping a strong reference "
        "and awaiting it or adding a done callback ensures exceptions are never swallowed."
    )
    url = "https://www.reddit.com/r/Python/comments/abc123/why_does_asyncio/"

    # 1. Successful post delegates to post_reddit_comment_human_paced and persists state
    with patch.object(sidecar, "verify_thread_safe_for_ra_zero", return_value=(True, "Safe")), \
            patch(
                "tools.resident_agents_watcher.post_reddit_comment_human_paced",
                return_value={
                    "ok": True,
                    "browser": "chrome_beta",
                    "account": "Zero-Coffee-Left",
                    "comment_id": "t1_new999",
                    "comment_url": "https://www.reddit.com/r/Python/comments/abc123/why_does_asyncio/new999/",
                },
            ) as mock_post:
        ok, msg, res = sidecar.post_approved_draft(
            thread_url=url,
            thing_id="t3_abc123",
            draft_text=valid_draft,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok is True, msg
        assert "u/Zero-Coffee-Left" in msg
        assert res["comment_id"] == "t1_new999"
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["thread_url"] == "https://old.reddit.com/r/Python/comments/abc123/why_does_asyncio/"
        assert mock_post.call_args.kwargs["thing_id"] == "t3_abc123"
        assert mock_post.call_args.kwargs["expected_account"] == "Zero-Coffee-Left"

        st = sidecar.load_state(state_file=state_path)
        assert "t3_abc123" in st["posted_ids"]
        assert st["posts_by_date"][today_pt] == 1
        assert st["last_post_ts"] == now_ts

    # 2. Enforces 6h spacing on a different thread 1 hour later
    with patch.object(sidecar, "verify_thread_safe_for_ra_zero") as mock_verify, \
            patch("tools.resident_agents_watcher.post_reddit_comment_human_paced") as mock_post_cd:
        ok_cd, msg_cd, res_cd = sidecar.post_approved_draft(
            thread_url="https://www.reddit.com/r/Python/comments/def456/other/",
            thing_id="t3_def456",
            draft_text=valid_draft,
            state_file=state_path,
            now_utc=now_ts + 3600.0,
        )
        assert ok_cd is False
        assert res_cd.get("cooldown_active") is True
        assert "cooldown" in msg_cd.lower()
        mock_verify.assert_not_called()
        mock_post_cd.assert_not_called()

    # 3. Enforces daily post cap (MAX_POSTS_PER_DAY = 2)
    st_cap = sidecar.load_state(state_file=state_path)
    st_cap["posts_by_date"][today_pt] = sidecar.MAX_POSTS_PER_DAY
    st_cap["last_post_ts"] = now_ts - 30000.0
    sidecar.save_state(st_cap, state_file=state_path)

    with patch.object(sidecar, "verify_thread_safe_for_ra_zero") as mock_verify_cap, \
            patch("tools.resident_agents_watcher.post_reddit_comment_human_paced") as mock_post_cap:
        ok_cap, msg_cap, res_cap = sidecar.post_approved_draft(
            thread_url="https://www.reddit.com/r/Python/comments/def456/other/",
            thing_id="t3_def456",
            draft_text=valid_draft,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_cap is False
        assert res_cap.get("rate_limited") is True
        assert "cap reached" in msg_cap.lower()
        mock_verify_cap.assert_not_called()
        mock_post_cap.assert_not_called()

    # 4. Aborts if pre-post safety check fails (e.g. prime416 commented after staging)
    with patch.object(sidecar, "verify_thread_safe_for_ra_zero", return_value=(False, "Peer/excluded account already commented in thread: prime416")), \
            patch("tools.resident_agents_watcher.post_reddit_comment_human_paced") as mock_post_blocked:
        ok_blk, msg_blk, res_blk = sidecar.post_approved_draft(
            thread_url="https://www.reddit.com/r/Python/comments/def456/other/",
            thing_id="t3_def456",
            draft_text=valid_draft,
            force=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_blk is False
        assert res_blk.get("safety_blocked") is True
        assert "prime416" in msg_blk
        mock_post_blocked.assert_not_called()


def test_run_ra_zero_karma_sidecar_staging_and_rate_limits(tmp_path: Path) -> None:
    state_path = tmp_path / "ra_zero_state.json"
    now_ts = 1796197627.0
    today_pt = datetime.fromtimestamp(now_ts, tz=sidecar.PT).strftime("%Y-%m-%d")
    cand = _make_post(
        fullname="t3_stage1",
        name="t3_stage1",
        id="stage1",
        url="https://www.reddit.com/r/Python/comments/stage1/async_help/",
    )
    valid_draft = (
        "Keeping a reference to created tasks in a module-level or instance set prevents "
        "Python from garbage-collecting pending tasks before they log errors."
    )
    scan_ok = {
        "ok": True,
        "skipped_printer": False,
        "account": "Zero-Coffee-Left",
        "is_suspended": False,
        "subreddits_scanned": ["Python"],
        "raw_count": 1,
        "candidates": [cand],
        "error": None,
    }
    top_comment = {
        "fullname": "t1_pb99",
        "author": "early_bird",
        "score": 88,
        "reply_count": 1,
        "body": "Setting a 10 minute kitchen timer keeps me from overthinking dinner.",
    }
    eval_ok = {
        "candidate": cand,
        "draft": valid_draft,
        "score": 87.5,
        "rationale": "Strong piggyback fit.",
        "reply_to_fullname": "t1_pb99",
        "reply_target_comment": top_comment,
    }

    # 1. Stages 1 Decision Card and persists state (including piggyback target)
    with patch.object(sidecar, "scan_rising_candidates_via_pixel", return_value=scan_ok), \
            patch.object(sidecar, "evaluate_candidates_llm", return_value=eval_ok), \
            patch("tools.forge.stage_decision", return_value={"ok": True, "decision_id": "dec-stage1"}) as mock_stage:
        ok, msg, extra = sidecar.run_ra_zero_karma_sidecar(
            post_discord=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok is True, msg
        assert extra["staged"] is True
        assert extra["decision"]["decision_id"] == "dec-stage1"
        assert extra["reply_to_fullname"] == "t1_pb99"
        mock_stage.assert_called_once()
        assert mock_stage.call_args.kwargs["payload"]["thing_id"] == "t1_pb99"

        st = sidecar.load_state(state_file=state_path)
        assert "t3_stage1" in st["staged_ids"]
        assert "t3_stage1" in st["seen_ids"]
        assert st["staged_by_date"][today_pt] == 1
        assert st["last_stage_ts"] == now_ts
        assert st["drafts"]["t3_stage1"]["status"] == "staged"
        assert st["drafts"]["t3_stage1"]["reply_to_fullname"] == "t1_pb99"

    # 2. Enforces 6h staging cooldown unless force=True or test=True
    with patch.object(sidecar, "scan_rising_candidates_via_pixel") as mock_scan_cd:
        ok_cd, _msg_cd, extra_cd = sidecar.run_ra_zero_karma_sidecar(
            state_file=state_path,
            now_utc=now_ts + 3600.0,
        )
        assert ok_cd is True
        assert extra_cd["skipped_rate_limit"] is True
        assert extra_cd["reason"] == "cooldown"
        mock_scan_cd.assert_not_called()

    # 3. Enforces daily staging cap (MAX_STAGED_PER_DAY = 2)
    st_cap = sidecar.load_state(state_file=state_path)
    st_cap["staged_by_date"][today_pt] = sidecar.MAX_STAGED_PER_DAY
    st_cap["last_stage_ts"] = now_ts - 30000.0
    sidecar.save_state(st_cap, state_file=state_path)

    with patch.object(sidecar, "scan_rising_candidates_via_pixel") as mock_scan_cap:
        ok_cap, _msg_cap, extra_cap = sidecar.run_ra_zero_karma_sidecar(
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_cap is True
        assert extra_cap["skipped_rate_limit"] is True
        assert extra_cap["reason"] == "daily_cap"
        mock_scan_cap.assert_not_called()

    # 4. test=True bypasses rate limits without staging or mutating state
    with patch.object(sidecar, "scan_rising_candidates_via_pixel", return_value=scan_ok) as mock_scan_test, \
            patch.object(sidecar, "evaluate_candidates_llm", return_value=eval_ok), \
            patch("tools.forge.stage_decision") as mock_stage_test:
        ok_test, msg_test, extra_test = sidecar.run_ra_zero_karma_sidecar(
            test=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_test is True
        assert "[TEST]" in msg_test
        assert extra_test["staged"] is False
        mock_scan_test.assert_called_once()
        mock_stage_test.assert_not_called()


def test_cli_main_post_draft_and_scan_flags(tmp_path: Path) -> None:
    draft_file = tmp_path / "draft.txt"
    draft_text = (
        "Store background tasks in a set and discard them inside task.add_done_callback "
        "so Python holds a strong reference until completion."
    )
    draft_file.write_text(draft_text, encoding="utf-8")

    # 1. --post-draft with --draft-file delegates to post_approved_draft -> post_reddit_comment_human_paced
    with patch.object(sidecar, "verify_thread_safe_for_ra_zero", return_value=(True, "Safe")), \
            patch.object(sidecar, "STATE_FILE", tmp_path / "state.json"), \
            patch(
                "tools.resident_agents_watcher.post_reddit_comment_human_paced",
                return_value={"ok": True, "comment_id": "t1_cli1", "comment_url": "https://www.reddit.com/r/Python/comments/abc123/c/cli1/"},
            ) as mock_post, \
            patch.object(
                sys,
                "argv",
                [
                    "ra_zero_karma_sidecar.py",
                    "--post-draft",
                    "--thread-url",
                    "https://www.reddit.com/r/Python/comments/abc123/test/",
                    "--thing-id",
                    "t3_abc123",
                    "--draft-file",
                    str(draft_file),
                ],
            ):
        try:
            sidecar.main()
            raise AssertionError("Expected SystemExit(0)")
        except SystemExit as exc:
            assert exc.code == 0
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["text"] == draft_text

    # 2. Scan CLI flags (--test --dry-run --quiet --no-post --channel-id --subreddits --force --force-pixel)
    with patch.object(sidecar, "run_ra_zero_karma_sidecar", return_value=(True, "", {})) as mock_run, \
            patch.object(
                sys,
                "argv",
                [
                    "ra_zero_karma_sidecar.py",
                    "--test",
                    "--dry-run",
                    "--quiet",
                    "--no-post",
                    "--channel-id",
                    "987654321",
                    "--subreddits",
                    "Python,linux",
                    "--force",
                    "--force-pixel",
                ],
            ):
        try:
            sidecar.main()
            raise AssertionError("Expected SystemExit(0)")
        except SystemExit as exc:
            assert exc.code == 0
        mock_run.assert_called_once_with(
            test=True,
            dry_run=True,
            quiet=True,
            post_discord=False,
            channel_id=987654321,
            subreddits=["Python", "linux"],
            force=True,
            force_pixel=True,
            auto_post=False,
        )

    # 3. --auto-post --quiet passes auto_post=True
    with patch.object(sidecar, "run_ra_zero_karma_sidecar", return_value=(True, "", {})) as mock_auto, \
            patch.object(sys, "argv", ["ra_zero_karma_sidecar.py", "--auto-post", "--quiet"]):
        try:
            sidecar.main()
            raise AssertionError("Expected SystemExit(0)")
        except SystemExit as exc:
            assert exc.code == 0
        mock_auto.assert_called_once_with(
            test=False,
            dry_run=False,
            quiet=True,
            post_discord=True,
            channel_id=sidecar.ZERO_CHAT_CHANNEL_ID,
            subreddits=None,
            force=False,
            force_pixel=False,
            auto_post=True,
        )

    # 4. --daily-summary --no-post --channel-id delegates to run_daily_reddit_summary
    with patch.object(sidecar, "run_daily_reddit_summary", return_value=(True, "summary ok", {})) as mock_sum, \
            patch.object(
                sys,
                "argv",
                ["ra_zero_karma_sidecar.py", "--daily-summary", "--no-post", "--channel-id", "12345", "--force-pixel"],
            ):
        try:
            sidecar.main()
            raise AssertionError("Expected SystemExit(0)")
        except SystemExit as exc:
            assert exc.code == 0
        mock_sum.assert_called_once_with(
            quiet=False,
            post_discord=False,
            channel_id=12345,
            force_pixel=True,
        )


def test_run_ra_zero_karma_sidecar_auto_post_silent_and_rate_limits(tmp_path: Path) -> None:
    state_path = tmp_path / "ra_zero_state.json"
    now_ts = 1797097627.0
    today_pt = datetime.fromtimestamp(now_ts, tz=sidecar.PT).strftime("%Y-%m-%d")
    cand = _make_post(
        fullname="t3_auto1",
        name="t3_auto1",
        id="auto1",
        subreddit="homelab",
        title="Proxmox ZFS ARC cap keeps eating swap",
        url="https://www.reddit.com/r/homelab/comments/auto1/proxmox_zfs/",
    )
    valid_draft = (
        "Setting zfs_arc_max in /etc/modprobe.d/zfs.conf and running update-initramfs -u "
        "immediately stopped Proxmox from pushing VMs into swap on my host."
    )
    scan_ok = {
        "ok": True,
        "skipped_printer": False,
        "account": "Zero-Coffee-Left",
        "is_suspended": False,
        "subreddits_scanned": ["homelab"],
        "raw_count": 1,
        "candidates": [cand],
        "error": None,
    }
    eval_ok = {
        "candidate": cand,
        "draft": valid_draft,
        "score": 90.0,
        "rationale": "Concrete ZFS tip.",
        "reply_to_fullname": "t3_auto1",
        "reply_target_comment": None,
    }

    # 1. Silent auto-post skips staging, posts directly, records state['drafts'] & state['draft_history']
    with patch.object(sidecar, "scan_rising_candidates_via_pixel", return_value=scan_ok), \
            patch.object(sidecar, "evaluate_candidates_llm", return_value=eval_ok), \
            patch("tools.forge.stage_decision") as mock_stage, \
            patch.object(sidecar, "verify_thread_safe_for_ra_zero", return_value=(True, "Safe")), \
            patch(
                "tools.resident_agents_watcher.post_reddit_comment_human_paced",
                return_value={
                    "ok": True,
                    "browser": "chrome_beta",
                    "account": "Zero-Coffee-Left",
                    "comment_id": "t1_auto_c1",
                    "comment_url": "https://www.reddit.com/r/homelab/comments/auto1/proxmox_zfs/auto_c1/",
                },
            ) as mock_post:
        ok, msg, extra = sidecar.run_ra_zero_karma_sidecar(
            quiet=True,
            auto_post=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok is True
        assert msg == ""
        assert extra["posted"] is True
        assert extra["staged"] is False
        assert extra["comment_id"] == "t1_auto_c1"
        assert extra["comment_url"] == "https://www.reddit.com/r/homelab/comments/auto1/proxmox_zfs/auto_c1/"
        mock_stage.assert_not_called()
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["expected_account"] == "Zero-Coffee-Left"

        st = sidecar.load_state(state_file=state_path)
        assert "t3_auto1" in st["posted_ids"]
        assert "t3_auto1" in st["seen_ids"]
        assert st["posts_by_date"][today_pt] == 1
        assert st["last_post_ts"] == now_ts
        assert st["staged_ids"] == []

        draft_entry = st["drafts"]["t3_auto1"]
        assert draft_entry["status"] == "posted"
        assert draft_entry["comment_id"] == "t1_auto_c1"
        assert draft_entry["comment_url"] == "https://www.reddit.com/r/homelab/comments/auto1/proxmox_zfs/auto_c1/"
        assert draft_entry["subreddit"] == "homelab"
        assert draft_entry["title"] == "Proxmox ZFS ARC cap keeps eating swap"
        assert draft_entry["url"] == "https://www.reddit.com/r/homelab/comments/auto1/proxmox_zfs/"
        assert draft_entry["draft"] == valid_draft
        assert draft_entry["posted_at"] == now_ts
        assert draft_entry["date"] == today_pt

        hist_entry = st["draft_history"][-1]
        assert hist_entry["status"] == "posted"
        assert hist_entry["comment_id"] == "t1_auto_c1"
        assert hist_entry["date"] == today_pt

    # 2. Enforces MIN_POST_INTERVAL_SEC before scanning when auto_post=True
    with patch.object(sidecar, "scan_rising_candidates_via_pixel") as mock_scan_cd:
        ok_cd, msg_cd, extra_cd = sidecar.run_ra_zero_karma_sidecar(
            quiet=True,
            auto_post=True,
            state_file=state_path,
            now_utc=now_ts + 3600.0,
        )
        assert ok_cd is True
        assert msg_cd == ""
        assert extra_cd["skipped_rate_limit"] is True
        assert extra_cd["reason"] == "cooldown"
        mock_scan_cd.assert_not_called()

    # 3. Enforces MAX_POSTS_PER_DAY before scanning when auto_post=True
    st_cap = sidecar.load_state(state_file=state_path)
    st_cap["posts_by_date"][today_pt] = sidecar.MAX_POSTS_PER_DAY
    st_cap["last_post_ts"] = now_ts - 30000.0
    sidecar.save_state(st_cap, state_file=state_path)

    with patch.object(sidecar, "scan_rising_candidates_via_pixel") as mock_scan_cap:
        ok_cap, _msg_cap, extra_cap = sidecar.run_ra_zero_karma_sidecar(
            quiet=False,
            auto_post=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_cap is True
        assert extra_cap["skipped_rate_limit"] is True
        assert extra_cap["reason"] == "daily_cap"
        mock_scan_cap.assert_not_called()


def test_run_daily_reddit_summary_formatting_and_dispatch(tmp_path: Path) -> None:
    state_path = tmp_path / "ra_zero_state.json"
    # 2026-12-11 21:00 PT = 2026-12-12 05:00 UTC
    now_ts = datetime(2026, 12, 11, 21, 0, tzinfo=sidecar.PT).timestamp()
    today_pt = "2026-12-11"
    yesterday_ts = now_ts - 86400.0

    sidecar.save_state(
        {
            "seen_ids": [],
            "staged_ids": [],
            "posted_ids": ["t3_p1", "t3_p2"],
            "draft_history": [
                {
                    "thing_id": "t3_p1",
                    "post_fullname": "t3_p1",
                    "subreddit": "homelab",
                    "title": "Synology Docker RAM tuning",
                    "url": "https://www.reddit.com/r/homelab/comments/p1/synology_docker/",
                    "comment_id": "t1_live1",
                    "comment_url": "https://www.reddit.com/r/homelab/comments/p1/synology_docker/live1/",
                    "status": "posted",
                    "posted_at": now_ts - 36000.0,
                    "date": today_pt,
                },
                {
                    "thing_id": "t3_p2",
                    "post_fullname": "t3_p2",
                    "subreddit": "selfhosted",
                    "title": "Immich reverse proxy cache",
                    "url": "https://www.reddit.com/r/selfhosted/comments/p2/immich_proxy/",
                    "comment_id": "t1_missing2",
                    "comment_url": "https://www.reddit.com/r/selfhosted/comments/p2/immich_proxy/missing2/",
                    "status": "posted",
                    "posted_at": now_ts - 18000.0,
                    "date": today_pt,
                },
            ],
            "drafts": {},
            "staged_by_date": {},
            "posts_by_date": {today_pt: 2},
            "last_scan_ts": 0,
            "last_stage_ts": 0,
            "last_post_ts": 0,
            "last_run_at": None,
        },
        state_file=state_path,
    )

    @contextmanager
    def fake_pixel_session(force: bool = False, browser: str = "chrome"):
        yield "http://127.0.0.1:9223"

    def _build_pw(eval_results: list[Any]):
        mock_page = MagicMock()
        mock_page.url = "https://old.reddit.com/"
        mock_page.evaluate.side_effect = eval_results
        mock_context = MagicMock()
        mock_context.pages = [mock_page]
        mock_browser = MagicMock()
        mock_browser.contexts = [mock_context]
        mock_pw_inst = MagicMock()
        mock_pw_inst.chromium.connect_over_cdp.return_value = mock_browser

        @contextmanager
        def fake_sync_pw():
            yield mock_pw_inst

        return types.SimpleNamespace(sync_playwright=fake_sync_pw), mock_page, mock_browser

    comments_listing = {
        "kind": "Listing",
        "data": {
            "children": [
                {
                    "kind": "t1",
                    "data": {
                        "name": "t1_live1",
                        "id": "live1",
                        "link_id": "t3_p1",
                        "subreddit": "homelab",
                        "link_title": "Synology Docker RAM tuning",
                        "permalink": "/r/homelab/comments/p1/synology_docker/live1/",
                        "score": 8,
                        "created_utc": now_ts - 36000.0,
                        "body": "Pinning container memory limits fixed it for me.",
                        "replies": {
                            "kind": "Listing",
                            "data": {
                                "children": [
                                    {"kind": "t1", "data": {"name": "t1_r1", "author": "op_user"}},
                                    {"kind": "t1", "data": {"name": "t1_r2", "author": "other_user"}},
                                ]
                            },
                        },
                    },
                },
                {
                    "kind": "t1",
                    "data": {
                        "name": "t1_rem3",
                        "id": "rem3",
                        "link_id": "t3_p3",
                        "subreddit": "3Dprinting",
                        "link_title": "Ender-3 bed adhesion check",
                        "permalink": "/r/3Dprinting/comments/p3/ender3_bed/rem3/",
                        "score": 1,
                        "created_utc": now_ts - 7200.0,
                        "body": "[removed]",
                        "removed_by_category": "moderator",
                        "replies": "",
                    },
                },
                {
                    "kind": "t1",
                    "data": {
                        "name": "t1_old",
                        "id": "old",
                        "link_id": "t3_old",
                        "subreddit": "LocalLLaMA",
                        "link_title": "Yesterday thread",
                        "permalink": "/r/LocalLLaMA/comments/old/yesterday/old/",
                        "score": 50,
                        "created_utc": yesterday_ts,
                        "body": "Should not appear in today's summary.",
                        "replies": "",
                    },
                },
            ]
        },
    }
    me_payload = {
        "data": {
            "name": "Zero-Coffee-Left",
            "total_karma": 42,
            "comment_karma": 39,
            "link_karma": 3,
        }
    }

    fake_pw, mock_page, mock_br = _build_pw(
        [
            {"ok": True, "name": "Zero-Coffee-Left", "is_suspended": False},
            {"me": me_payload, "comments": comments_listing},
        ]
    )
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch("tools.outbox.queue_outbox_message", return_value={"id": "msg-1"}) as mock_outbox, \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw}):
        ok, report, meta = sidecar.run_daily_reddit_summary(
            quiet=False,
            post_discord=True,
            channel_id=1542081375287640084,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok is True
        assert meta["total_karma"] == 42
        assert meta["comment_karma"] == 39
        assert meta["link_karma"] == 3
        assert len(meta["comments"]) == 3
        assert "`" not in report
        assert "u/Zero-Coffee-Left Daily Reddit Summary (2026-12-11 PT)" in report
        assert "- Account Karma: 42 total (39 comment, 3 post)" in report
        assert "- Comments Today: 3" in report
        assert "- r/homelab: [Synology Docker RAM tuning](<https://www.reddit.com/r/homelab/comments/p1/synology_docker/live1/>) | score 8 | 2 replies | live" in report
        assert "- r/3Dprinting: [Ender-3 bed adhesion check](<https://www.reddit.com/r/3Dprinting/comments/p3/ender3_bed/rem3/>) | score 1 | 0 replies | removed" in report
        assert "- r/selfhosted: [Immich reverse proxy cache](<https://www.reddit.com/r/selfhosted/comments/p2/immich_proxy/missing2/>) | score 0 | 0 replies | removed" in report
        assert "Yesterday thread" not in report

        mock_outbox.assert_called_once_with(
            channel="1542081375287640084",
            content=report,
            source_turn="zero_coffee_left_daily_summary",
        )
        assert "https://old.reddit.com/user/Zero-Coffee-Left/comments.json?limit=25" in str(mock_page.evaluate.call_args_list[1])
        mock_br.close.assert_called_once()

    # Printer conflict skips cleanly
    with patch.object(sidecar, "check_printer_conflict", return_value=(True, "Printer active")), \
            patch("tools.outbox.queue_outbox_message") as mock_outbox_skip:
        ok_skip, msg_skip, meta_skip = sidecar.run_daily_reddit_summary(
            quiet=True,
            post_discord=True,
            state_file=state_path,
            now_utc=now_ts,
        )
        assert ok_skip is True
        assert msg_skip == ""
        assert meta_skip["skipped_printer"] is True
        mock_outbox_skip.assert_not_called()


def test_run_daily_reddit_summary_ignores_other_account_history(tmp_path):
    """Legacy u/RA_Zero history entries must not leak into u/Zero-Coffee-Left daily summaries."""
    state_path = tmp_path / "karma_state.json"
    now_ts = datetime(2026, 12, 11, 21, 0, tzinfo=sidecar.PT).timestamp()
    state = sidecar._default_state()
    state["draft_history"].append(
        {
            "account": "RA_Zero",
            "post_fullname": "t3_1yidh7o",
            "subreddit": "CasualConversation",
            "title": "Who loves houseplants?",
            "url": "https://www.reddit.com/r/CasualConversation/comments/1yidh7o/who_loves_houseplants/",
            "status": "posted",
            "posted_at": now_ts - 3600,
            "comment_id": "t1_19tyw6si4e0zn",
            "date": "2026-12-11",
        }
    )
    sidecar.save_state(state, state_file=state_path)

    mock_page = MagicMock()
    mock_page.url = "https://old.reddit.com/"
    mock_page.evaluate.side_effect = [
        {"ok": True, "name": "Zero-Coffee-Left", "is_suspended": False},
        {
            "me": {"data": {"name": "Zero-Coffee-Left", "total_karma": 1, "comment_karma": 0, "link_karma": 1}},
            "comments": {"data": {"children": []}},
        },
    ]
    mock_context = MagicMock()
    mock_context.pages = [mock_page]
    mock_browser = MagicMock()
    mock_browser.contexts = [mock_context]
    mock_pw_inst = MagicMock()
    mock_pw_inst.chromium.connect_over_cdp.return_value = mock_browser

    @contextmanager
    def fake_sync_pw():
        yield mock_pw_inst

    fake_pw = types.SimpleNamespace(sync_playwright=fake_sync_pw)

    @contextmanager
    def fake_pixel_session(**_kwargs):
        yield "http://127.0.0.1:9222"

    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw}):
        ok, summary, meta = sidecar.run_daily_reddit_summary(
            quiet=False,
            post_discord=False,
            state_file=state_path,
            now_utc=now_ts,
        )

    assert ok is True
    assert meta["comments"] == []
    assert "Comments Today: 0" in summary
    assert "Who loves houseplants?" not in summary
