"""Unit tests for tools/ra_zero_karma_sidecar.py (Chunk 1)."""

from __future__ import annotations

import json
import re
import sys
import types
from contextlib import contextmanager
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
        "subreddit": "Python",
        "author": "helpful_dev_99",
        "title": "Why does asyncio.create_task drop exceptions if you do not await it?",
        "selftext": "I noticed background tasks silently swallow errors in my script.",
        "created_utc": now_ts - 3600.0,
        "score": 25,
        "ups": 25,
        "num_comments": 12,
        "is_rising": True,
        "locked": False,
        "removed": False,
        "stickied": False,
        "over_18": False,
        "archived": False,
        "permalink": "/r/Python/comments/abc123/why_does_asyncio/",
    }
    base.update(overrides)
    return base


def test_constants_and_rate_limits() -> None:
    assert set(sidecar.RA_ZERO_KARMA_SUBREDDITS) == {
        "explainlikeimfive",
        "NoStupidQuestions",
        "todayilearned",
        "docker",
        "linux",
        "Python",
        "HomeNetworking",
        "LifeProTips",
    }
    assert sidecar.EXCLUDED_SUBREDDITS == {"residentagents", "fantasybaseball"}
    assert {"prime416", "ra_zero", "xvx016_aerial", "amosstationbot", "[deleted]", "automoderator"} <= sidecar.EXCLUDED_AUTHORS
    assert sidecar.MAX_STAGED_PER_DAY == 2
    assert sidecar.MAX_POSTS_PER_DAY == 2
    assert sidecar.MIN_STAGE_INTERVAL_SEC == 21600
    assert sidecar.MIN_POST_INTERVAL_SEC == 21600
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
    for sub in ("ResidentAgents", "r/residentagents", "fantasybaseball"):
        ok_sub, _ = sidecar.is_eligible_candidate(_make_post(subreddit=sub), now_utc=now_ts)
        assert ok_sub is False

    # Author exclusions
    for author in ("prime416", "u/prime416", "RA_Zero", "XVX016_Aerial", "AmosStationBot", "[deleted]", "AutoModerator", ""):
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

    # Age bounds (0.42..6.0 hours)
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 900.0), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 7 * 3600.0), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(created_utc=now_ts - 0.5 * 3600.0), now_utc=now_ts)[0] is True

    # Score bound (>= 10)
    assert sidecar.is_eligible_candidate(_make_post(score=9, ups=9), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(score=10, ups=10), now_utc=now_ts)[0] is True

    # Comment count bounds (3..80)
    assert sidecar.is_eligible_candidate(_make_post(num_comments=2), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(num_comments=81), now_utc=now_ts)[0] is False
    assert sidecar.is_eligible_candidate(_make_post(num_comments=3), now_utc=now_ts)[0] is True
    assert sidecar.is_eligible_candidate(_make_post(num_comments=80), now_utc=now_ts)[0] is True


def test_compute_momentum_score_ranking() -> None:
    now_ts = 1796197627.0
    fast_rising = _make_post(created_utc=now_ts - 3600.0, score=80, num_comments=25, is_rising=True)
    slow_post = _make_post(created_utc=now_ts - 3600.0, score=15, num_comments=25, is_rising=True)
    assert sidecar.compute_momentum_score(fast_rising, now_utc=now_ts) > sidecar.compute_momentum_score(slow_post, now_utc=now_ts)

    # Sweet spot comment count (5..45) beats <5 and >45 at identical velocity
    sweet_spot = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_rising=True)
    too_quiet = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=3, is_rising=True)
    too_crowded = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=75, is_rising=True)
    assert sidecar.compute_momentum_score(sweet_spot, now_utc=now_ts) > sidecar.compute_momentum_score(too_quiet, now_utc=now_ts)
    assert sidecar.compute_momentum_score(sweet_spot, now_utc=now_ts) > sidecar.compute_momentum_score(too_crowded, now_utc=now_ts)

    # Rising bonus boosts score
    non_rising = _make_post(created_utc=now_ts - 3600.0, score=20, num_comments=20, is_rising=False)
    assert sidecar.compute_momentum_score(sweet_spot, now_utc=now_ts) > sidecar.compute_momentum_score(non_rising, now_utc=now_ts)


def test_validate_draft_text() -> None:
    good = (
        "Python keeps a reference to the task object internally while it is pending, "
        "so exceptions stay attached until you await it or attach a done callback. "
        "Adding task.add_done_callback makes uncaught tracebacks surface immediately."
    )
    assert sidecar.validate_draft_text(good)[0] is True

    # Length bounds
    assert sidecar.validate_draft_text("Too short.")[0] is False
    assert sidecar.validate_draft_text("x " * 400)[0] is False

    # Em dash and double hyphen
    assert sidecar.validate_draft_text(good + " Here is why\u2014it helps.")[0] is False
    assert sidecar.validate_draft_text(good + " Here is why -- it helps.")[0] is False

    # Banned AI markers and promo
    for bad_word in ("delve", "tapestry", "seamless", "robust", "game-changer", "as an AI", "r/ResidentAgents"):
        bad_text = f"You should {bad_word} into how asyncio tasks work in Python scripts today."
        ok, reason = sidecar.validate_draft_text(bad_text)
        assert ok is False, f"Expected rejection for {bad_word}: {reason}"


def test_evaluate_candidates_llm() -> None:
    now_ts = 1796197627.0
    candidates: list[dict[str, Any]] = [
        _make_post(
            fullname=f"t3_c{i}",
            name=f"t3_c{i}",
            id=f"c{i}",
            score=10 + i * 5,
            num_comments=15,
            created_utc=now_ts - 3600.0,
        )
        for i in range(15)
    ]

    valid_draft = (
        "If you create a background task with asyncio.create_task without keeping a strong reference, "
        "Python can garbage-collect it mid-flight and swallow errors until shutdown. "
        "Store tasks in a set and attach a done callback that logs exceptions."
    )
    mock_ok = {
        "selected_index": 0,
        "score": 88.0,
        "rationale": "Clear Python asyncio pitfall with actionable answer.",
        "comment_draft": valid_draft,
    }

    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value=mock_ok) as mock_llm:
        res = sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts)
        assert res is not None
        # Highest momentum candidate (i=14, score=80) is sorted to index 0
        assert res["candidate"]["fullname"] == "t3_c14"
        assert res["score"] == 88.0
        assert res["draft"] == valid_draft

        # Verify top 12 cap and timeout=45, job_key='ra_zero_karma_draft'
        call_kwargs = mock_llm.call_args.kwargs
        assert call_kwargs["job_key"] == "ra_zero_karma_draft"
        assert call_kwargs["timeout"] == 45
        assert '"index": 11' in call_kwargs["prompt"]
        assert '"index": 12' not in call_kwargs["prompt"]

    # Rejects score < 80
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value={**mock_ok, "score": 79.0}):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None

    # Rejects selected_index None
    with patch("tools.llm_sidecar.call_sidecar_llm_json", return_value={"selected_index": None, "score": 20.0, "comment_draft": ""}):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None

    # Rejects banned draft content even when LLM score >= 80
    with patch(
        "tools.llm_sidecar.call_sidecar_llm_json",
        return_value={**mock_ok, "comment_draft": "Let us delve into this robust solution—it is seamless."},
    ):
        assert sidecar.evaluate_candidates_llm(candidates, now_utc=now_ts) is None


def test_scan_rising_candidates_via_pixel() -> None:
    now_ts = 1796197627.0
    captured_browser_arg: list[str] = []

    @contextmanager
    def fake_pixel_session(force: bool = False, browser: str = "chrome"):
        captured_browser_arg.append(browser)
        yield "http://127.0.0.1:9223"

    def _build_fake_playwright(me_payload: dict[str, Any], feeds_payload: dict[str, Any]):
        mock_page = MagicMock()
        mock_page.url = "https://old.reddit.com/"
        mock_page.evaluate.side_effect = [me_payload, feeds_payload]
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
        return fake_module, mock_context, mock_browser

    # 1. Non-RA_Zero account is rejected
    fake_pw_wrong_user, _ctx1, br1 = _build_fake_playwright(
        {"ok": True, "name": "prime416", "is_suspended": False},
        {},
    )
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs") as mock_close_tabs, \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw_wrong_user}):
        res_wrong = sidecar.scan_rising_candidates_via_pixel(now_utc=now_ts)
        assert res_wrong["ok"] is False
        assert "not u/RA_Zero" in res_wrong["error"]
        assert captured_browser_arg[-1] == "chrome_beta"
        assert mock_close_tabs.call_count >= 2  # pre-clean + finally
        br1.close.assert_called_once()

    # 2. Suspended RA_Zero account is rejected
    fake_pw_susp, _, _ = _build_fake_playwright(
        {"ok": True, "name": "RA_Zero", "is_suspended": True},
        {},
    )
    with patch.object(sidecar, "check_printer_conflict", return_value=(False, "Clear")), \
            patch.object(sidecar, "pixel_session", side_effect=fake_pixel_session), \
            patch.object(sidecar, "close_extra_tabs"), \
            patch.dict(sys.modules, {"playwright.sync_api": fake_pw_susp}):
        res_susp = sidecar.scan_rising_candidates_via_pixel(now_utc=now_ts)
        assert res_susp["ok"] is False
        assert res_susp["is_suspended"] is True

    # 3. Valid RA_Zero session scans 4-5 subs, filters prime416/seen/ineligible, sorts by momentum
    eligible_low = _make_post(name="t3_low", fullname="t3_low", id="low", subreddit="linux", score=12, num_comments=6, created_utc=now_ts - 3600.0)
    eligible_high = _make_post(name="t3_high", fullname="t3_high", id="high", subreddit="Python", score=65, num_comments=22, created_utc=now_ts - 3600.0)
    prime_touched = _make_post(name="t3_prime", fullname="t3_prime", id="prime", subreddit="Python", score=90, num_comments=20, created_utc=now_ts - 3600.0)
    already_seen = _make_post(name="t3_seen", fullname="t3_seen", id="seen", subreddit="linux", score=95, num_comments=20, created_utc=now_ts - 3600.0)

    def _listing(items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"data": {"children": [{"kind": "t3", "data": it} for it in items]}}

    with patch("tools.ra_zero_karma_sidecar.random.randint", return_value=4), \
            patch("tools.ra_zero_karma_sidecar.random.sample", return_value=["Python", "linux", "docker", "HomeNetworking"]):
        feeds = {
            "Python": _listing([eligible_high, prime_touched]),
            "linux": _listing([eligible_low, already_seen]),
            "docker": _listing([]),
            "HomeNetworking": _listing([]),
        }
        fake_pw_ok, _, br_ok = _build_fake_playwright(
            {"ok": True, "name": "RA_Zero", "is_suspended": False},
            feeds,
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
            assert res_ok["account"] == "RA_Zero"
            assert len(res_ok["subreddits_scanned"]) == 4
            assert [c["fullname"] for c in res_ok["candidates"]] == ["t3_high", "t3_low"]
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
