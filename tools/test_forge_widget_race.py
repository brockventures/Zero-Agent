"""Unit tests for #forge build widget atomic claim sentinel and backfill grace window."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
elif sys.path[0] != _REPO_ROOT:
    sys.path.remove(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

import tools.forge as forge_mod


def _insert_test_build(
    db_path: Path,
    build_id: str,
    *,
    status: str = "queued",
    forge_message_id: int | None = None,
    created_at: float | None = None,
    updated_at: float | None = None,
) -> None:
    now = time.time()
    c_ts = now if created_at is None else created_at
    u_ts = c_ts if updated_at is None else updated_at
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_builds (
                id, title, objective, repo, tier, origin_channel_id,
                forge_message_id, status, created_at, updated_at
            ) VALUES (?, ?, 'test objective', '/workspace', 2, ?, ?, ?, ?, ?)
            """,
            (
                build_id,
                f"Build {build_id}",
                forge_mod.ZERO_OPS_CHANNEL_ID,
                forge_message_id,
                status,
                c_ts,
                u_ts,
            ),
        )


def _get_message_id(db_path: Path, build_id: str) -> int | None:
    with forge_mod.get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT forge_message_id FROM forge_builds WHERE id = ?",
            (build_id,),
        ).fetchone()
    return None if row is None else row["forge_message_id"]


def test_concurrent_post_or_update_build_widget_posts_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_race.db"
    forge_mod.init_forge_db(db_path)
    build_id = "fg-race-001"
    _insert_test_build(db_path, build_id, forge_message_id=None)

    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    post_calls: list[dict] = []
    patch_calls: list[int] = []
    call_lock = threading.Lock()
    barrier = threading.Barrier(2)
    post_entered = threading.Event()
    loser_done = threading.Event()
    results: list[int | None] = [None, None]
    errors: list[BaseException] = []

    def fake_post(payload: dict, forge_channel_id: int, token: str | None, db_path: Path | str = "") -> int:
        with call_lock:
            post_calls.append(payload)
        post_entered.set()
        assert loser_done.wait(timeout=3.0), "Second caller did not finish while winner held -1 claim"
        return 777000111

    def fake_patch(
        msg_id: int,
        payload: dict,
        forge_channel_id: int,
        token: str | None,
        db_path: Path | str = "",
    ) -> tuple[bool, int]:
        with call_lock:
            patch_calls.append(msg_id)
        return True, 200

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)
    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", fake_patch)

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=3.0)
            res = forge_mod.post_or_update_build_widget(build_id, db_path=db_path)
            results[idx] = res
            if res is None:
                loser_done.set()
        except (AssertionError, OSError, RuntimeError, threading.BrokenBarrierError, TimeoutError) as exc:
            errors.append(exc)
            loser_done.set()

    threads = [threading.Thread(target=worker, args=(0,)), threading.Thread(target=worker, args=(1,))]
    for t in threads:
        t.start()
    assert post_entered.wait(timeout=3.0), "Winner never entered _post_forge_channel_message"
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert not errors
    assert len(post_calls) == 1
    assert len(patch_calls) == 0
    assert results.count(777000111) == 1
    assert results.count(None) == 1
    assert _get_message_id(db_path, build_id) == 777000111


def test_post_failure_or_exception_releases_claim_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_release.db"
    forge_mod.init_forge_db(db_path)
    build_id = "fg-release-001"
    _insert_test_build(db_path, build_id, forge_message_id=None)

    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", lambda **kwargs: None)
    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) is None
    assert _get_message_id(db_path, build_id) is None

    def raise_post(**kwargs: object) -> int:
        raise RuntimeError("transient discord outage")

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", raise_post)
    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) is None
    assert _get_message_id(db_path, build_id) is None

    post_calls: list[int] = []

    def ok_post(**kwargs: object) -> int:
        post_calls.append(1)
        return 888000222

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", ok_post)
    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) == 888000222
    assert len(post_calls) == 1
    assert _get_message_id(db_path, build_id) == 888000222


def test_stale_claim_reclaimed_and_fresh_claim_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_stale.db"
    forge_mod.init_forge_db(db_path)
    fresh_id = "fg-fresh-claim"
    stale_id = "fg-stale-claim"
    now = time.time()
    _insert_test_build(
        db_path,
        fresh_id,
        forge_message_id=forge_mod._WIDGET_CLAIM_SENTINEL,
        created_at=now - 20.0,
        updated_at=now - 5.0,
    )
    _insert_test_build(
        db_path,
        stale_id,
        forge_message_id=forge_mod._WIDGET_CLAIM_SENTINEL,
        created_at=now - 60.0,
        updated_at=now - (forge_mod._WIDGET_CLAIM_TTL_SECONDS + 5.0),
    )

    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    post_calls: list[str] = []
    patch_calls: list[int] = []

    def fake_post(payload: dict, **kwargs: object) -> int:
        post_calls.append(payload["embeds"][0]["title"])
        return 999000333

    def fake_patch(msg_id: int, **kwargs: object) -> tuple[bool, int]:
        patch_calls.append(msg_id)
        return True, 200

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)
    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", fake_patch)

    assert forge_mod.post_or_update_build_widget(fresh_id, db_path=db_path) is None
    assert _get_message_id(db_path, fresh_id) == forge_mod._WIDGET_CLAIM_SENTINEL
    assert len(post_calls) == 0
    assert len(patch_calls) == 0

    assert forge_mod.post_or_update_build_widget(stale_id, db_path=db_path) == 999000333
    assert _get_message_id(db_path, stale_id) == 999000333
    assert len(post_calls) == 1
    assert len(patch_calls) == 0


def test_heal_db_and_backfill_widgets_respects_grace_window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_backfill.db"
    forge_mod.init_forge_db(db_path)
    now = time.time()
    recent_id = "fg-recent-build"
    old_id = "fg-old-build"
    _insert_test_build(db_path, recent_id, status="queued", forge_message_id=None, created_at=now - 3.0)
    _insert_test_build(
        db_path,
        old_id,
        status="running",
        forge_message_id=None,
        created_at=now - (forge_mod._WIDGET_BACKFILL_GRACE_SECONDS + 10.0),
    )

    monkeypatch.setattr(forge_mod, "_is_prod_forge_env", lambda p=None: True)
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    posted_titles: list[str] = []

    def fake_post(payload: dict, **kwargs: object) -> int:
        posted_titles.append(payload["embeds"][0]["title"])
        return 444000555

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    supervisor = forge_mod.ForgeSupervisor(db_path=db_path)
    backfilled = supervisor._heal_db_and_backfill_widgets()

    assert backfilled == [old_id]
    assert len(posted_titles) == 1
    assert _get_message_id(db_path, recent_id) is None
    assert _get_message_id(db_path, old_id) == 444000555


def test_patch_failure_handling_and_prune_ignores_sentinel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_patch_prune.db"
    forge_mod.init_forge_db(db_path)
    b_404 = "fg-patch-404"
    b_500 = "fg-patch-500"
    b_sentinel = "fg-prune-sentinel"
    now = time.time()
    _insert_test_build(db_path, b_404, forge_message_id=111111)
    _insert_test_build(db_path, b_500, forge_message_id=222222)
    _insert_test_build(
        db_path,
        b_sentinel,
        status="cancelled",
        forge_message_id=forge_mod._WIDGET_CLAIM_SENTINEL,
        created_at=now - 4000.0,
        updated_at=now - 4000.0,
    )

    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    post_calls: list[int] = []
    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", lambda **kwargs: (post_calls.append(1) or 333333))

    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", lambda *a, **kw: (False, 500))
    assert forge_mod.post_or_update_build_widget(b_500, db_path=db_path) is None
    assert _get_message_id(db_path, b_500) == 222222
    assert len(post_calls) == 0

    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", lambda *a, **kw: (False, 404))
    assert forge_mod.post_or_update_build_widget(b_404, db_path=db_path) == 333333
    assert _get_message_id(db_path, b_404) == 333333
    assert len(post_calls) == 1

    pruned = forge_mod.prune_completed_build_widgets(ttl_seconds=3600.0, db_path=db_path, delete_remote=False)
    assert b_sentinel not in pruned
    assert _get_message_id(db_path, b_sentinel) == forge_mod._WIDGET_CLAIM_SENTINEL
