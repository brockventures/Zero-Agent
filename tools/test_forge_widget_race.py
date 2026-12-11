"""Unit tests for #forge build widget atomic claim sentinel and backfill grace window."""

from __future__ import annotations

import contextlib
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

    def fake_post(
        payload: dict,
        forge_channel_id: int,
        token: str | None,
        db_path: Path | str = "",
        preview_text: str | None = None,
    ) -> int:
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


def _extract_v2_header_text(payload: dict) -> str:
    assert payload.get("flags") == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert "content" not in payload
    assert "embeds" not in payload
    container = payload["components"][0]
    assert container["type"] == 17
    header = container["components"][0]
    if header["type"] == 9:
        return header["components"][0]["content"]
    assert header["type"] == 10
    return header["content"]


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
        post_calls.append(_extract_v2_header_text(payload))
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
        posted_titles.append(_extract_v2_header_text(payload))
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


def _insert_test_chunk(
    db_path: Path,
    build_id: str,
    chunk_index: int,
    title: str,
    *,
    status: str = "pending",
    started_at: float | None = None,
    completed_at: float | None = None,
    pr_number: int | None = None,
    diff_stat: str = "",
    live_status: str = "",
    last_error: str = "",
    verification_cmd: str = "pytest tools/test_forge.py",
) -> None:
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO forge_chunks (
                build_id, chunk_index, title, status, target_files_json, instructions,
                verification_cmd, started_at, completed_at, pr_number, diff_stat, live_status, last_error
            ) VALUES (?, ?, ?, ?, '["tools/forge.py"]', 'Do work', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                build_id,
                chunk_index,
                title,
                status,
                verification_cmd,
                started_at,
                completed_at,
                pr_number,
                diff_stat,
                live_status,
                last_error,
            ),
        )


def test_render_build_widget_v2_payload_states_avatar_dividers_and_done_means_done(tmp_path: Path) -> None:
    db_path = tmp_path / "forge_v2_build.db"
    forge_mod.init_forge_db(db_path)
    now = 1_760_000_200.0
    build_id = "fg-v2-build-1"
    _insert_test_build(db_path, build_id, status="running", created_at=now - 90.0, updated_at=now)
    _insert_test_chunk(
        db_path,
        build_id,
        0,
        "First Chunk",
        status="merged",
        started_at=now - 80.0,
        completed_at=now - 50.0,
        pr_number=42,
        diff_stat="1 file changed, 10 insertions(+), 2 deletions(-)",
    )
    _insert_test_chunk(
        db_path,
        build_id,
        1,
        "Second Chunk",
        status="running",
        started_at=now - 30.0,
        live_status="Editing forge.py",
    )
    _insert_test_chunk(db_path, build_id, 2, "Third Chunk", status="pending")

    avatar = "https://cdn.discordapp.com/avatars/123/abc.png?size=128"
    payload = forge_mod.render_build_widget_v2_payload(build_id, db_path=db_path, avatar_url=avatar, now=now)

    assert payload["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert "content" not in payload
    assert "embeds" not in payload
    container = payload["components"][0]
    assert container["type"] == 17
    assert container["accent_color"] == forge_mod.FORGE_V2_COLOR_RUNNING

    children = container["components"]
    header = children[0]
    assert header["type"] == 9
    assert header["accessory"] == {"type": 11, "media": {"url": avatar}}
    header_text = header["components"][0]["content"]
    assert f"### Build {build_id}" in header_text
    assert header_text == f"### Build {build_id}\n-# Running · 1/3"
    assert "`" not in header_text

    # Only 2 separators total (1 after header, 1 before footer; no inter-chunk dividers)
    separators = [c for c in children if c["type"] == 14]
    assert len(separators) == 2

    texts = [c["content"] for c in children if c["type"] == 10]
    assert any(t == "✅ 1. First Chunk\n-# 30s · PR #42 · +10/-2" for t in texts)
    assert any(
        t == f"🔄 **2. Second Chunk**\n-# ⚡ Editing forge.py · <t:{int(now - 30.0)}:R>"
        for t in texts
    )
    assert any(t == "-# ○ 3. Third Chunk" for t in texts)
    assert texts[-1] == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Started <t:{int(now - 90.0)}:t>"
    assert "`" not in texts[-1]

    # Done-means-done guard: build marked completed while chunk 3 is still pending -> Partially Completed (0xE0AF68)
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'completed', updated_at = ? WHERE id = ?", (now, build_id))
    partial_payload = forge_mod.render_build_widget_v2_payload(build_id, db_path=db_path, now=now)
    partial_container = partial_payload["components"][0]
    assert partial_container["accent_color"] == forge_mod.FORGE_V2_COLOR_WARNING
    assert partial_container["components"][0]["type"] == 10  # no avatar_url -> TextDisplay
    assert "Partially Completed · 1/3 · 30s" in partial_container["components"][0]["content"]
    partial_footer = partial_container["components"][-1]["content"]
    assert partial_footer == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now - 50.0)}:t> · Clears in 1h"
    assert ":R>" not in partial_footer

    # All chunks merged -> Completed (0x73DACA)
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE forge_chunks SET status = 'merged', started_at = ?, completed_at = ? WHERE build_id = ?",
            (now - 60.0, now, build_id),
        )
    done_payload = forge_mod.render_build_widget_v2_payload(build_id, db_path=db_path, now=now)
    done_container = done_payload["components"][0]
    assert done_container["accent_color"] == forge_mod.FORGE_V2_COLOR_COMPLETED
    assert "Completed · 3/3 · 1m 0s" in done_container["components"][0]["content"]
    done_footer = done_container["components"][-1]["content"]
    assert done_footer == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"
    assert ":R>" not in done_footer


def test_render_build_widget_v2_payload_caps_components_and_summarizes_over_8_chunks(tmp_path: Path) -> None:
    db_path = tmp_path / "forge_v2_cap.db"
    forge_mod.init_forge_db(db_path)
    now = 1_760_000_500.0
    build_id = "fg-v2-large"
    _insert_test_build(db_path, build_id, status="running", created_at=now - 500.0, updated_at=now)
    for idx in range(12):
        c_status = "merged" if idx < 7 else ("running" if idx == 7 else "pending")
        _insert_test_chunk(
            db_path,
            build_id,
            idx,
            f"Chunk {idx + 1} " + ("X" * 160),
            status=c_status,
            started_at=now - 100.0 if c_status != "pending" else None,
            completed_at=now - 50.0 if c_status == "merged" else None,
            live_status="Long live activity " + ("Y" * 200) if c_status == "running" else "",
        )

    payload = forge_mod.render_build_widget_v2_payload(build_id, db_path=db_path, avatar_url="https://example.com/a.png", now=now)
    assert forge_mod._count_v2_components(payload["components"]) <= 40
    assert forge_mod._total_v2_text_chars(payload["components"]) <= 3800
    texts = [c["content"] for c in payload["components"][0]["components"] if c["type"] == 10]
    assert any("earlier chunk" in t and "merged" in t for t in texts)


def test_render_job_widget_v2_payload_lifecycle_and_log_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_v2_job.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)

    now = 1_760_001_000.0
    task_id = "dt-v2-job-1"
    t_dir = tasks_dir / task_id
    t_dir.mkdir(parents=True, exist_ok=True)
    log_file = t_dir / "run.log"
    log_file.write_text(
        "--- [Detached Runner] Started ---\n"
        "--- Command: pytest tools/test_forge_widget_race.py ---\n"
        "[Detached Runner] Booting\n"
        "Running suite...\n"
        "2 passed in 0.5s\n",
        encoding="utf-8",
    )
    meta = {
        "task_id": task_id,
        "name": "Detached Verification Sweep",
        "command": "pytest tools/test_forge_widget_race.py -q",
        "channel": "zero-ops",
        "cwd": "/workspace",
        "status": "running",
        "start_time": now - 25.0,
        "log_file": str(log_file),
    }
    forge_mod._write_job_meta(task_id, meta, db_path=db_path)

    active_payload = forge_mod.render_job_widget_v2_payload(
        task_id,
        db_path=db_path,
        avatar_url="https://cdn.discordapp.com/avatars/1/2.png",
        now=now,
    )
    assert active_payload["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    c_active = active_payload["components"][0]
    assert c_active["accent_color"] == forge_mod.FORGE_V2_COLOR_RUNNING
    assert c_active["components"][0]["type"] == 9
    active_texts = [c["content"] for c in c_active["components"] if c["type"] == 10]
    active_header = c_active["components"][0]["components"][0]["content"]
    assert active_header == "### Detached Verification Sweep\n-# Running"
    assert len([c for c in c_active["components"] if c["type"] == 14]) == 2
    assert active_texts[0] == f"🔄 **Running…**\n-# ⚡ 2 passed in 0.5s · <t:{int(now - 25.0)}:R>"
    assert not any("pytest tools/test_forge_widget_race.py -q" in t for t in active_texts)
    assert not any("**Recent Output:**" in t or "```text" in t for t in active_texts)
    assert "--- [Detached Runner]" not in "\n".join(active_texts)
    assert active_texts[-1] == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Started <t:{int(now - 25.0)}:t>"
    assert ":R>" not in active_texts[-1]

    meta["status"] = "completed"
    meta["end_time"] = now
    meta["duration_seconds"] = 25.0
    forge_mod._write_job_meta(task_id, meta, db_path=db_path)
    done_payload = forge_mod.render_job_widget_v2_payload(task_id, db_path=db_path, now=now)
    c_done = done_payload["components"][0]
    assert c_done["accent_color"] == forge_mod.FORGE_V2_COLOR_COMPLETED
    done_texts = [c["content"] for c in c_done["components"] if c["type"] == 10]
    assert done_texts[0] == "### Detached Verification Sweep\n-# Completed · 25s"
    assert not any("pytest tools/test_forge_widget_race.py -q" in t for t in done_texts)
    assert not any("· *25s*" in t for t in done_texts)
    assert not any("**Recent Output:**" in t for t in done_texts)
    assert done_texts[1] == "✅ Finished cleanly."
    assert done_texts[-1] == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"
    assert ":R>" not in done_texts[-1]
    assert forge_mod._count_v2_components(done_payload["components"]) <= 40


def test_webhook_with_components_query_and_v2_payload_sanitization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_wh.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(
        forge_mod,
        "_get_vulcan_webhook",
        lambda db_path=None, forge_channel_id=None: {"id": "555", "token": "sec-tok", "name": "Vulcan"},
    )

    seen_posts: list[tuple[str, dict]] = []
    seen_patches: list[tuple[str, dict]] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    def fake_post(url: str, json: dict | None = None, timeout: int = 10, **kwargs: object) -> _Resp:
        seen_posts.append((url, dict(json or {})))
        return _Resp(200, {"id": "9001"})

    def fake_patch(url: str, json: dict | None = None, timeout: int = 10, **kwargs: object) -> _Resp:
        seen_patches.append((url, dict(json or {})))
        if url.endswith("/messages/400?with_components=true"):
            return _Resp(400)
        return _Resp(200, {})

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)
    monkeypatch.setattr(forge_mod.requests, "patch", fake_patch)

    v2_payload = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "content": "",
        "embeds": [],
        "components": [{"type": 17, "accent_color": 0x7AA2F7, "components": [{"type": 10, "content": "hi"}]}],
    }
    msg_id = forge_mod._post_forge_channel_message(v2_payload, forge_mod.FORGE_CHANNEL_ID, token="bot-tok", db_path=db_path)
    assert msg_id == 9001
    assert len(seen_posts) == 1
    post_url, post_json = seen_posts[0]
    assert post_url == "https://discord.com/api/v10/webhooks/555/sec-tok?wait=true"
    assert post_json == {
        "username": "Vulcan",
        "content": "hi",
        "allowed_mentions": {"parse": []},
    }
    assert "flags" not in post_json
    assert "embeds" not in post_json
    assert "components" not in post_json

    assert len(seen_patches) == 1
    upgrade_url, upgrade_json = seen_patches[0]
    assert upgrade_url == "https://discord.com/api/v10/webhooks/555/sec-tok/messages/9001?with_components=true"
    assert "username" not in upgrade_json
    assert upgrade_json["content"] is None
    assert upgrade_json["embeds"] == []
    assert upgrade_json["attachments"] == []
    assert upgrade_json["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert upgrade_json["components"] == v2_payload["components"]

    ok_patch, code = forge_mod._patch_forge_channel_message(9001, v2_payload, forge_mod.FORGE_CHANNEL_ID, token="bot-tok", db_path=db_path)
    assert (ok_patch, code) == (True, 200)
    patch_url, patch_json = seen_patches[1]
    assert patch_url == "https://discord.com/api/v10/webhooks/555/sec-tok/messages/9001?with_components=true"
    assert "content" not in patch_json
    assert "embeds" not in patch_json

    # HTTP 400 from webhook must surface directly (not masked by bot token 403)
    ok_400, code_400 = forge_mod._patch_forge_channel_message(400, v2_payload, forge_mod.FORGE_CHANNEL_ID, token="bot-tok", db_path=db_path)
    assert (ok_400, code_400) == (False, 400)
    assert len(seen_patches) == 3


def test_build_and_job_widgets_fallback_to_legacy_embed_on_http_400(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_400_fallback.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "mock-token")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)
    monkeypatch.setattr(forge_mod, "_resolve_vulcan_avatar_url", lambda *a, **kw: None)

    build_id = "fg-legacy-400"
    _insert_test_build(db_path, build_id, status="running", forge_message_id=123456)
    _insert_test_chunk(db_path, build_id, 0, "Chunk 1", status="running")

    task_id = "dt-legacy-400"
    forge_mod._write_job_meta(
        task_id,
        {
            "task_id": task_id,
            "name": "Legacy Job",
            "command": "echo hi",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "running",
            "start_time": time.time() - 5.0,
            "forge_message_id": 654321,
        },
        db_path=db_path,
    )

    patch_attempts: list[tuple[int, dict]] = []
    post_attempts: list[dict] = []

    def fake_patch(msg_id: int, payload: dict, **kwargs: object) -> tuple[bool, int]:
        patch_attempts.append((msg_id, payload))
        if int(payload.get("flags") or 0) & forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG:
            return False, 400
        return True, 200

    def fake_post(payload: dict, **kwargs: object) -> int:
        post_attempts.append(payload)
        return 999999

    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", fake_patch)
    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) == 123456
    assert forge_mod.post_or_update_job_widget(task_id, db_path=db_path) == 654321
    assert len(post_attempts) == 0
    assert len(patch_attempts) == 4
    assert patch_attempts[0][1]["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert "embeds" in patch_attempts[1][1]
    assert patch_attempts[2][1]["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert "embeds" in patch_attempts[3][1]


def test_resolve_vulcan_avatar_url_caches_and_respects_test_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "forge_avatar.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "_VULCAN_AVATAR_URL_CACHE", {})
    monkeypatch.setattr(
        forge_mod,
        "_get_vulcan_webhook",
        lambda db_path=None, forge_channel_id=None: {"id": "777", "token": "wh-tok", "name": "Vulcan"},
    )

    # Unmocked requests.get under pytest -> immediately blocked, returns None
    assert forge_mod._resolve_vulcan_avatar_url("bot-tok", db_path=db_path) is None

    get_calls: list[str] = []

    class _AvatarResp:
        status_code = 200

        def json(self) -> dict:
            return {"id": "777", "avatar": "a_vulcanhash"}

    def fake_get(url: str, **kwargs: object) -> _AvatarResp:
        get_calls.append(url)
        return _AvatarResp()

    monkeypatch.setattr(forge_mod.requests, "get", fake_get)
    first = forge_mod._resolve_vulcan_avatar_url("bot-tok", db_path=db_path)
    second = forge_mod._resolve_vulcan_avatar_url("bot-tok", db_path=db_path)
    assert first == "https://cdn.discordapp.com/avatars/777/a_vulcanhash.gif?size=128"
    assert second == first
    assert len(get_calls) == 1


def test_render_build_widget_v2_single_chunk_hides_count_and_terminal_finish_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_v2_single_chunk.db"
    forge_mod.init_forge_db(db_path)
    now = 1_760_002_000.0

    # 1-chunk running build omits '0 of 1 chunks' and keeps Started :R> footer
    single_id = "fg-v2-single-1"
    _insert_test_build(db_path, single_id, status="running", created_at=now - 45.0, updated_at=now - 5.0)
    _insert_test_chunk(db_path, single_id, 0, "Only Chunk", status="running", started_at=now - 40.0)

    running_payload = forge_mod.render_build_widget_v2_payload(single_id, db_path=db_path, now=now)
    running_header = _extract_v2_header_text(running_payload)
    assert "0 of 1 chunks" not in running_header
    assert "0/1" not in running_header
    assert "chunks" not in running_header
    assert "·  ·" not in running_header
    assert running_header == f"### Build {single_id}\n-# Running"
    running_children = running_payload["components"][0]["components"]
    assert len([c for c in running_children if c["type"] == 14]) == 2
    assert running_children[2]["content"] == f"🔄 **1. Only Chunk**\n-# started <t:{int(now - 40.0)}:R>"
    assert (
        running_children[-1]["content"]
        == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Started <t:{int(now - 45.0)}:t>"
    )

    # 1-chunk completed build omits '1/1' and renders static <t:...:t> Done timestamp
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET status = 'completed', updated_at = ? WHERE id = ?", (now - 2.0, single_id))
        conn.execute(
            "UPDATE forge_chunks SET status = 'merged', started_at = ?, completed_at = ? WHERE build_id = ?",
            (now - 40.0, now - 10.0, single_id),
        )
    completed_payload = forge_mod.render_build_widget_v2_payload(single_id, db_path=db_path, now=now)
    completed_header = _extract_v2_header_text(completed_payload)
    assert "1 of 1 chunks" not in completed_header
    assert "1/1" not in completed_header
    assert "chunks" not in completed_header
    assert completed_header == f"### Build {single_id}\n-# Completed · 30s"
    completed_footer = completed_payload["components"][0]["components"][-1]["content"]
    assert (
        completed_footer
        == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now - 10.0)}:t> · Clears in 1h"
    )
    assert ":R>" not in completed_footer

    # Empty chunk_ends with updated_at -> uses updated_at for finish_epoch (e.g. cancelled build)
    cancelled_id = "fg-v2-cancelled-1"
    _insert_test_build(db_path, cancelled_id, status="cancelled", created_at=now - 120.0, updated_at=now - 20.0)
    _insert_test_chunk(db_path, cancelled_id, 0, "Pending Chunk", status="pending")
    cancelled_payload = forge_mod.render_build_widget_v2_payload(cancelled_id, db_path=db_path, now=now)
    cancelled_footer = cancelled_payload["components"][0]["components"][-1]["content"]
    assert (
        cancelled_footer
        == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now - 20.0)}:t> · Clears in 1h"
    )
    assert ":R>" not in cancelled_footer

    # Empty chunk_ends and updated_at is None -> falls back to now (ts)
    failed_id = "fg-v2-failed-ts"
    fake_build = {
        "id": failed_id,
        "title": f"Build {failed_id}",
        "repo": "/workspace",
        "origin_channel_id": forge_mod.ZERO_OPS_CHANNEL_ID,
        "origin_thread_id": None,
        "status": "failed",
        "created_at": now - 55.0,
        "updated_at": None,
    }

    class _FakeCursor:
        def __init__(self, row: dict | None, rows: list[dict]) -> None:
            self._row = row
            self._rows = rows

        def fetchone(self) -> dict | None:
            return self._row

        def fetchall(self) -> list[dict]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, params: tuple[object, ...] = ()) -> _FakeCursor:
            if "FROM forge_builds" in sql:
                return _FakeCursor(fake_build, [])
            return _FakeCursor(None, [])

    monkeypatch.setattr(forge_mod, "get_db_connection", lambda *_a, **_kw: contextlib.nullcontext(_FakeConn()))
    failed_payload = forge_mod.render_build_widget_v2_payload(failed_id, db_path=db_path, now=now)
    failed_header = _extract_v2_header_text(failed_payload)
    assert failed_header == f"### Build {failed_id}\n-# Failed · 55s"
    failed_footer = failed_payload["components"][0]["components"][-1]["content"]
    assert failed_footer == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"
    assert ":R>" not in failed_footer


def test_render_build_widget_v2_verifying_failed_and_missing_compact_no_backticks(tmp_path: Path) -> None:
    db_path = tmp_path / "forge_v2_compact_variants.db"
    forge_mod.init_forge_db(db_path)
    now = 1_760_002_500.0

    # Missing build fallback uses ### heading
    missing_payload = forge_mod.render_build_widget_v2_payload("fg-does-not-exist", db_path=db_path, now=now)
    assert _extract_v2_header_text(missing_payload) == "### ⚠️ Build fg-does-not-exist not found"

    # Verifying + failed chunks strip backticks and keep verifying to strictly 2 lines
    build_id = "fg-v2-verify-fail"
    _insert_test_build(db_path, build_id, status="running", created_at=now - 80.0, updated_at=now)
    _insert_test_chunk(
        db_path,
        build_id,
        0,
        "Verify Chunk",
        status="verifying",
        started_at=now - 25.0,
        verification_cmd="pytest `tools/test_forge.py`",
    )
    _insert_test_chunk(
        db_path,
        build_id,
        1,
        "Broken Chunk",
        status="failed",
        started_at=now - 40.0,
        completed_at=now - 30.0,
        last_error="AssertionError: expected `foo` == `bar`",
    )

    payload = forge_mod.render_build_widget_v2_payload(build_id, db_path=db_path, now=now)
    children = payload["components"][0]["components"]
    assert len([c for c in children if c["type"] == 14]) == 2
    texts = [c["content"] for c in children if c["type"] == 10]
    assert texts[1] == (
        f"🔄 **1. Verify Chunk**\n"
        f"-# 🧪 Running Maker-Checker gate (pytest tools/test_forge.py) · <t:{int(now - 25.0)}:R>"
    )
    assert texts[1].count("\n") == 1
    assert texts[2] == "❌ **2. Broken Chunk** · *10s*\n-# ⚠️ AssertionError: expected foo == bar"
    assert all("`" not in t for t in texts)


def test_render_job_widget_v2_terminal_finish_epoch_fallbacks_and_active_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_v2_job_finish.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    now = 1_760_003_000.0

    # Missing job fallback uses ### heading
    missing_payload = forge_mod.render_job_widget_v2_payload("dt-does-not-exist", db_path=db_path, now=now)
    assert _extract_v2_header_text(missing_payload) == "### ⚠️ Job dt-does-not-exist not found"

    # Active starting job preserves Started <t:...:t> and strips backticks from repo_name
    starting_id = "dt-starting-1"
    forge_mod._write_job_meta(
        starting_id,
        {
            "task_id": starting_id,
            "name": "Boot Job",
            "command": "echo boot",
            "channel": "zero-ops",
            "cwd": "/tmp/my`repo",
            "status": "starting",
            "start_time": now - 5.0,
        },
        db_path=db_path,
    )
    starting_payload = forge_mod.render_job_widget_v2_payload(starting_id, db_path=db_path, now=now)
    starting_texts = [c["content"] for c in starting_payload["components"][0]["components"] if c["type"] == 10]
    assert starting_texts[0] == "### Boot Job\n-# Starting"
    assert starting_texts[1] == f"🔄 **Starting…**\n-# started <t:{int(now - 5.0)}:R>"
    assert not any("echo boot" in t for t in starting_texts)
    assert not any("`" in t for t in starting_texts)
    assert starting_texts[-1] == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · myrepo · Started <t:{int(now - 5.0)}:t>"
    assert ":R>" not in starting_texts[-1]

    # Terminal failed job without end_time falls back to start_time + max(0.0, duration_seconds)
    no_end_id = "dt-failed-no-end"
    forge_mod._write_job_meta(
        no_end_id,
        {
            "task_id": no_end_id,
            "name": "Failed Job",
            "command": "false",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "failed",
            "start_time": now - 100.0,
            "duration_seconds": 35.0,
        },
        db_path=db_path,
    )
    no_end_payload = forge_mod.render_job_widget_v2_payload(no_end_id, db_path=db_path, now=now)
    no_end_footer = no_end_payload["components"][0]["components"][-1]["content"]
    assert no_end_footer == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now - 65.0)}:t> · Clears in 1h"
    assert ":R>" not in no_end_footer

    # Terminal cancelled job without end_time or duration_seconds falls back to ts
    fallback_ts_id = "dt-cancelled-ts"
    forge_mod._write_job_meta(
        fallback_ts_id,
        {
            "task_id": fallback_ts_id,
            "name": "Cancelled Job",
            "command": "sleep 10",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "cancelled",
            "start_time": now - 12.0,
        },
        db_path=db_path,
    )
    fallback_payload = forge_mod.render_job_widget_v2_payload(fallback_ts_id, db_path=db_path, now=now)
    fallback_footer = fallback_payload["components"][0]["components"][-1]["content"]
    assert fallback_footer == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"
    assert ":R>" not in fallback_footer


def test_format_channel_mention_registry_and_edge_cases() -> None:
    assert forge_mod._format_channel_mention("homelab") == "<#1544955535722545253>"
    assert forge_mod._format_channel_mention("#Homelab") == "<#1544955535722545253>"
    assert forge_mod._format_channel_mention("<#1544955535722545253>") == "<#1544955535722545253>"
    assert forge_mod._format_channel_mention("1544955535722545253") == "<#1544955535722545253>"
    assert forge_mod._format_channel_mention("baseball") == f"<#{forge_mod.BASEBALL_CHANNEL_ID}>"
    assert forge_mod._format_channel_mention("zero-chat") == f"<#{forge_mod.ZERO_CHAT_CHANNEL_ID}>"
    assert forge_mod._format_channel_mention("zero-ops") == f"<#{forge_mod.ZERO_OPS_CHANNEL_ID}>"
    assert forge_mod._format_channel_mention("") == f"<#{forge_mod.ZERO_CHAT_CHANNEL_ID}>"
    assert forge_mod._format_channel_mention("custom-room") == "#custom-room"


def test_job_outcome_summary_trailing_json_and_non_json_filtering(tmp_path: Path) -> None:
    # 1. Direct summary / result_summary override with 260-char trim
    long_summary = "S" * 300
    assert len(forge_mod._extract_job_outcome_summary({"summary": long_summary})) <= 260
    assert forge_mod._extract_job_outcome_summary({"result_summary": "  Deployed cleanly\n  0 errors  "}) == "Deployed cleanly\n0 errors"

    # 2. Trailing pretty-printed JSON with nested deploy.message, nulls/falses, and exit banners
    json_log = tmp_path / "json_job.log"
    json_log.write_text(
        "--- [Detached Runner] Started at 2026-12-06T19:00:00Z ---\n"
        "--- Command: python3 scripts/daily_theme.py ---\n"
        "--- Target Channel: homelab | Timeout: 300s ---\n"
        "Generating theme assets...\n"
        "{\n"
        '  "status": "ok",\n'
        '  "style_label": "Solstice Paper",\n'
        '  "target_date": "2026-12-06",\n'
        '  "deploy": {\n'
        '    "deployed": true,\n'
        '    "message": "Published theme to Host 2",\n'
        '    "error": null\n'
        "  },\n"
        '  "dry_run": false,\n'
        '  "error": null\n'
        "}\n"
        "--- Exit Code: 0 ---\n"
        "[Detached Runner] Task completed successfully in 12s.\n",
        encoding="utf-8",
    )
    summary = forge_mod._extract_job_outcome_summary({"log_file": str(json_log)})
    assert summary == "Solstice Paper · 2026-12-06\nPublished theme to Host 2"
    assert "{" not in summary
    assert "}" not in summary
    assert "null" not in summary
    assert "false" not in summary

    # 3. Trailing JSON containing only null/false/empty does NOT fall back to plain-text log lines
    null_json_log = tmp_path / "null_json.log"
    null_json_log.write_text(
        "[2026-12-06 11:30:00] [INFO] Synced 14 playlists\n"
        "2026-12-06T11:30:01Z INFO: All checks passed\n"
        "{\n"
        '  "error": null,\n'
        '  "dry_run": false,\n'
        '  "warnings": []\n'
        "}\n",
        encoding="utf-8",
    )
    fallback_summary = forge_mod._extract_job_outcome_summary({"log_file": str(null_json_log)})
    assert fallback_summary == ""

    # 4. Arbitrary plain-text / noisy logs (including SUMMARY skipped lines) never scrape onto cards
    noisy_log = tmp_path / "noisy.log"
    noisy_log.write_text(
        "[2026-12-06 11:30:00] [INFO] Verified backups intact\n"
        "{\n"
        '"stale_key": null,\n'
        "error: null\n"
        "}\n"
        "]\n",
        encoding="utf-8",
    )
    assert forge_mod._extract_job_outcome_summary({"log_file": str(noisy_log)}) == ""

    skipped_log = tmp_path / "skipped_summary.log"
    skipped_log.write_text("SUMMARY skipped: 0 []\n", encoding="utf-8")
    assert forge_mod._extract_job_outcome_summary({"log_file": str(skipped_log)}) == ""

    # 5. Large (>32KB) log still reads bounded tail and extracts trailing JSON
    large_log = tmp_path / "large.log"
    filler = ("2026-12-06 10:00:00 [INFO] " + ("x" * 100) + "\n") * 450
    large_log.write_text(
        filler + '{"status": "ok", "message": "Compacted 8 shards", "count": 8, "error": null}\n',
        encoding="utf-8",
    )
    assert forge_mod._extract_job_outcome_summary({"log_file": str(large_log)}) == "Compacted 8 shards"


def test_job_outcome_summary_filters_raw_data_dumps_and_preserves_prose(tmp_path: Path) -> None:
    # 1. Multi-section diagnostic log ending with HA entity tuple dump returns "" (no walk-back leak)
    ha_log = tmp_path / "ha_diag.log"
    ha_log.write_text(
        "=== Outage Diagnostics ===\n"
        "Checked 12 Thread endpoints successfully\n"
        "=== HA History (09:00Z-10:30Z) ===\n"
        "HA History (09:00Z-10:30Z):\n"
        "binary_sensor.slzb_06p7_thread_internet: "
        "[('2026-12-10T09:00:00+00:00', 'on'), ('2026-12-10T09:25:15.093057+00:00', 'off')]\n",
        encoding="utf-8",
    )
    assert forge_mod._extract_job_outcome_summary({"log_file": str(ha_log)}) == ""

    # 2. Raw dumps, tracebacks, dividers, numeric lines, headings, and trailing JSON arrays all filter to ""
    dump_cases = [
        ("dict_repr.log", "Earlier clean line\n=== Raw Dict ===\n{'status': 'ok', 'count': 3}\n"),
        ("list_repr.log", "Earlier clean line\n=== Raw List ===\n[(1, 'a'), (2, 'b')]\n"),
        ("empty_coll.log", "Earlier clean line\nTables: []\nData: {}\n"),
        ("dotted_entity.log", "Earlier clean line\nswitch.living_room_x: state=on\nsensor.temp = 68.4\n"),
        ("object_repr.log", "Earlier clean line\n=== Object ===\n<homeassistant.core.State object at 0x7f8a1c2b3d40>\n"),
        (
            "kv_iso.log",
            "Earlier clean line\n=== Event ===\nentity=binary_sensor.slzb state=on last_changed=2026-12-10T09:00:00+00:00\n",
        ),
        ("uptime_nums.log", "Earlier clean line\n1128556.13 8438043.12\n42\n"),
        (
            "traceback.log",
            'Earlier clean line\nTraceback (most recent call last):\n  File "tools/probe.py", line 18, in main\n',
        ),
        ("dividers.log", "Earlier clean line\n=== Diagnostics ===\n\x1b[36m----------------\x1b[0m\n"),
        ("headings.log", "Earlier clean line\nMatching HA entities:\nHA History (09:00Z-10:30Z):\n"),
        (
            "json_array.log",
            'Probed 12 sensors\n[\n  {\n    "entity_id": "binary_sensor.slzb",\n    "state": "on"\n  }\n]\n',
        ),
    ]
    for fname, body in dump_cases:
        p = tmp_path / fname
        p.write_text(body, encoding="utf-8")
        assert forge_mod._extract_job_outcome_summary({"log_file": str(p)}) == "", f"Failed to filter {fname}"

    # 3. Plain-text mixed logs and prose log lines are NEVER scraped onto completed cards
    mixed_log = tmp_path / "mixed.log"
    mixed_log.write_text(
        "=== Sync Summary ===\n"
        "Synced 14 devices cleanly\n"
        "Tables: ['events', 'sessions']\n",
        encoding="utf-8",
    )
    assert forge_mod._extract_job_outcome_summary({"log_file": str(mixed_log)}) == ""

    prose_cases = [
        "v1.2: Deployed cleanly",
        "[sync] Updated 12 items, 0 failed",
        "(dry-run) Synced 3 files, 0 errors",
        "Result: (3 passed, 0 failed)",
        "--dry-run completed cleanly",
        "SUMMARY skipped: 0 []",
    ]
    for idx, line in enumerate(prose_cases):
        p = tmp_path / f"prose_{idx}.log"
        p.write_text(line + "\n", encoding="utf-8")
        assert forge_mod._extract_job_outcome_summary({"log_file": str(p)}) == ""
        assert forge_mod._extract_job_outcome_summary({"summary": line, "log_file": str(p)}) == line

    # 4. Structured trailing JSON continues to synthesize when valid
    json_log = tmp_path / "structured_ok.log"
    json_log.write_text('Running check\n{"status": "ok", "message": "Synced 14 devices", "count": 14}\n', encoding="utf-8")
    assert forge_mod._extract_job_outcome_summary({"log_file": str(json_log)}) == "Synced 14 devices"


def test_render_job_widget_v2_completed_raw_dump_falls_back_to_finished_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_v2_raw_dump.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)
    now = 1_760_006_000.0

    job_id = "dt-outage-diag"
    job_dir = tasks_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    job_log = job_dir / "run.log"
    job_log.write_text(
        "--- [Detached Runner] Started ---\n"
        "=== Probe Summary ===\n"
        "Probed Thread border router endpoints\n"
        "HA History (09:00Z-10:30Z):\n"
        "binary_sensor.slzb_06p7_thread_internet: "
        "[('2026-12-10T09:00:00+00:00', 'on'), ('2026-12-10T09:25:15.093057+00:00', 'off')]\n"
        "--- Exit Code: 0 ---\n",
        encoding="utf-8",
    )
    forge_mod._write_job_meta(
        job_id,
        {
            "task_id": job_id,
            "name": "Dec 10 Outage Diagnostics",
            "command": "python3 tools/outage_diag.py",
            "channel": "homelab",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 15.0,
            "end_time": now,
            "duration_seconds": 15.0,
            "log_file": str(job_log),
        },
        db_path=db_path,
    )

    payload = forge_mod.render_job_widget_v2_payload(job_id, db_path=db_path, now=now)
    texts = [c["content"] for c in payload["components"][0]["components"] if c["type"] == 10]
    assert texts[1] == "✅ Finished cleanly."
    assert not any("binary_sensor" in t for t in texts)
    assert not any("Probed Thread" in t for t in texts)


def test_render_job_widget_v2_completed_clean_card_vs_failed_trace_and_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_v2_polish.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)
    now = 1_760_005_000.0

    # Completed job with trailing JSON, homelab channel, and summary_url
    comp_id = "dt-polished-done"
    comp_dir = tasks_dir / comp_id
    comp_dir.mkdir(parents=True, exist_ok=True)
    comp_log = comp_dir / "run.log"
    comp_log.write_text(
        "--- [Detached Runner] Started ---\n"
        "{\n"
        '  "style_label": "Alpine Slate",\n'
        '  "target_date": "2026-12-06",\n'
        '  "deploy": {"message": "Synced dashboard theme"},\n'
        '  "error": null\n'
        "}\n",
        encoding="utf-8",
    )
    forge_mod._write_job_meta(
        comp_id,
        {
            "task_id": comp_id,
            "name": "Hearth Daily Theme",
            "command": "python3 /workspace/tools/very_long_cli_command.py --flag alpha --flag beta",
            "channel": "homelab",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 176.0,
            "end_time": now,
            "duration_seconds": 176.0,
            "log_file": str(comp_log),
            "summary_url": " https://example.com/reports/daily-theme ",
        },
        db_path=db_path,
    )
    done_payload = forge_mod.render_job_widget_v2_payload(comp_id, db_path=db_path, now=now)
    done_texts = [c["content"] for c in done_payload["components"][0]["components"] if c["type"] == 10]
    assert done_texts[0] == (
        "### Hearth Daily Theme\n"
        "-# Completed · 2m 56s · [View Summary](<https://example.com/reports/daily-theme>)"
    )
    assert done_texts[1] == "✅ Alpine Slate · 2026-12-06\nSynced dashboard theme"
    assert done_texts[2] == f"-# <#1544955535722545253> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"
    assert not any("very_long_cli_command.py" in t for t in done_texts)
    assert not any("**Recent Output:**" in t for t in done_texts)
    assert not any("· *2m 56s*" in t for t in done_texts)

    # Completed job with empty log falls back cleanly
    empty_id = "dt-polished-empty"
    forge_mod._write_job_meta(
        empty_id,
        {
            "task_id": empty_id,
            "name": "Silent Job",
            "command": "true",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 5.0,
            "end_time": now,
            "duration_seconds": 5.0,
        },
        db_path=db_path,
    )
    empty_payload = forge_mod.render_job_widget_v2_payload(empty_id, db_path=db_path, now=now)
    empty_texts = [c["content"] for c in empty_payload["components"][0]["components"] if c["type"] == 10]
    assert empty_texts[1] == "✅ Finished cleanly."

    # Failed job hides raw command, surfaces compact status + concise error line, without raw code block
    fail_id = "dt-polished-fail"
    fail_dir = tasks_dir / fail_id
    fail_dir.mkdir(parents=True, exist_ok=True)
    fail_log = fail_dir / "run.log"
    fail_log.write_text("Traceback (most recent call last):\nRuntimeError: `boom`\n", encoding="utf-8")
    forge_mod._write_job_meta(
        fail_id,
        {
            "task_id": fail_id,
            "name": "Broken Job",
            "command": "python3 tools/broken.py --strict",
            "channel": "homelab",
            "cwd": "/workspace",
            "status": "failed",
            "start_time": now - 42.0,
            "end_time": now,
            "duration_seconds": 42.0,
            "log_file": str(fail_log),
        },
        db_path=db_path,
    )
    fail_payload = forge_mod.render_job_widget_v2_payload(fail_id, db_path=db_path, now=now)
    assert len([c for c in fail_payload["components"][0]["components"] if c["type"] == 14]) == 2
    fail_texts = [c["content"] for c in fail_payload["components"][0]["components"] if c["type"] == 10]
    assert fail_texts[0] == "### Broken Job\n-# Failed · 42s"
    assert fail_texts[1] == "❌ **Failed**\n-# ⚠️ RuntimeError: boom"
    assert not any("broken.py" in t for t in fail_texts)
    assert not any("**Recent Output:**" in t or "```text" in t for t in fail_texts)
    assert fail_texts[2] == f"-# <#1544955535722545253> · Zero-Agent · Done <t:{int(now)}:t> · Clears in 1h"


def test_resolve_job_author_and_start_job_created_by(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forge_mod, "_get_current_agent_key", lambda: "vulcan")

    assert forge_mod._resolve_job_author({"created_by": "Ivy", "channel": "zero-ops"}) == "ivy"
    assert forge_mod._resolve_job_author({"spec_author": "ZERO", "channel": "baseball"}) == "zero"
    assert forge_mod._resolve_job_author({"channel": "baseball"}) == "ivy"
    assert forge_mod._resolve_job_author({"channel": "#Baseball"}) == "ivy"
    assert forge_mod._resolve_job_author({"channel": f"<#{forge_mod.BASEBALL_CHANNEL_ID}>"}) == "ivy"
    assert forge_mod._resolve_job_author({"channel": forge_mod.BASEBALL_CHANNEL_ID}) == "ivy"
    assert forge_mod._resolve_job_author({"channel": "forge"}) == "vulcan"
    assert forge_mod._resolve_job_author({"channel": f"<#{forge_mod.FORGE_CHANNEL_ID}>"}) == "vulcan"
    assert forge_mod._resolve_job_author({"channel": "zero-ops"}) == "zero"
    assert forge_mod._resolve_job_author(None) == "zero"

    db_path = tmp_path / "forge_job_author.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")

    class _DummyProc:
        pid = 42424

    monkeypatch.setattr(forge_mod.subprocess, "Popen", lambda *a, **kw: _DummyProc())
    monkeypatch.setattr(forge_mod, "sync_forge_channel_header", lambda **kw: None)

    monkeypatch.setattr(forge_mod, "_get_current_agent_key", lambda: "ivy")
    meta_ivy = forge_mod.start_job(
        command="echo hello",
        channel="baseball",
        name="Ivy Job",
        db_path=db_path,
        skip_preflight=True,
    )
    assert meta_ivy["created_by"] == "ivy"

    meta_explicit = forge_mod.start_job(
        command="echo override",
        channel="zero-ops",
        name="Explicit Zero Job",
        db_path=db_path,
        skip_preflight=True,
        created_by="zero",
    )
    assert meta_explicit["created_by"] == "zero"


def test_post_or_update_job_widget_uses_launching_agent_avatar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_job_avatar.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "bot-tok")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)

    avatar_calls: list[str] = []
    posted_payloads: list[dict] = []

    def fake_resolve_avatar(agent_key: str | None, token: str | None, **kw: object) -> str:
        avatar_calls.append(str(agent_key))
        return f"https://cdn.discordapp.com/avatars/{agent_key}/hash.png?size=128"

    def fake_post(payload: dict, **kw: object) -> int:
        posted_payloads.append(payload)
        return 777001

    monkeypatch.setattr(forge_mod, "_resolve_agent_avatar_url", fake_resolve_avatar)
    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    task_id = "dt-ivy-avatar"
    forge_mod._write_job_meta(
        task_id,
        {
            "task_id": task_id,
            "name": "Morning Statcast Sync",
            "command": "python3 tools/sync.py",
            "channel": "baseball",
            "cwd": "/workspace",
            "status": "running",
            "start_time": time.time() - 10.0,
        },
        db_path=db_path,
    )

    msg_id = forge_mod.post_or_update_job_widget(task_id, db_path=db_path)
    assert msg_id == 777001
    assert avatar_calls == ["ivy"]
    header_sec = posted_payloads[0]["components"][0]["components"][0]
    assert header_sec["type"] == 9
    assert header_sec["accessory"]["media"]["url"] == "https://cdn.discordapp.com/avatars/ivy/hash.png?size=128"


def test_extract_job_log_tail_strips_ansi_and_box_drawing(tmp_path: Path) -> None:
    log_file = tmp_path / "noisy_ansi.log"
    log_file.write_text(
        "\x1b[90m--- [Detached Runner] Started ---\x1b[0m\n"
        "├──────────────────────────────┤\n"
        "│   \n"
        "\x1b[36m│\x1b[0m  ├── \x1b[1mStep 1:\x1b[0m   fetching   data\n"
        "└── Step 2: processing\n"
        "│ Step 3: validating\n"
        "Step 4: ok\n"
        "Step 5: " + ("x" * 100) + "\n",
        encoding="utf-8",
    )
    tail = forge_mod._extract_job_log_tail(str(log_file))
    assert len(tail) == 5
    assert tail[0] == "Step 1: fetching data"
    assert tail[1] == "Step 2: processing"
    assert tail[2] == "Step 3: validating"
    assert tail[3] == "Step 4: ok"
    assert len(tail[4]) == 90
    assert tail[4].endswith("...")
    assert "\x1b" not in "\n".join(tail)


def test_render_job_widget_v2_status_variants_and_stale_checklist_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    db_path = tmp_path / "forge_job_variants.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)
    now = 1_760_010_000.0

    # Running job with summary override + 5-line 360-char output cap
    run_id = "dt-var-run"
    run_dir = tasks_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    run_log = run_dir / "run.log"
    run_log.write_text("\n".join(f"Line {i}: " + ("a" * 80) for i in range(6)) + "\n", encoding="utf-8")
    forge_mod._write_job_meta(
        run_id,
        {
            "task_id": run_id,
            "name": "Sync Job",
            "command": "bash tools/secret_cmd.sh",
            "summary": "Syncing nightly\n  warehouse tables",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "running",
            "start_time": now - 15.0,
            "log_file": str(run_log),
        },
        db_path=db_path,
    )
    run_payload = forge_mod.render_job_widget_v2_payload(run_id, db_path=db_path, now=now)
    run_texts = [c["content"] for c in run_payload["components"][0]["components"] if c["type"] == 10]
    assert run_texts[0] == "### Sync Job\n-# Running"
    assert run_texts[1].startswith("🔄 **Syncing nightly warehouse tables**\n-# ⚡ Line 5: ")
    assert run_texts[1].endswith(f" · <t:{int(now - 15.0)}:R>")
    assert not any("secret_cmd.sh" in t for t in run_texts)
    assert not any("**Recent Output:**" in t or "```text" in t for t in run_texts)
    assert run_texts[-1] == f"-# <#{forge_mod.ZERO_OPS_CHANNEL_ID}> · Zero-Agent · Started <t:{int(now - 15.0)}:t>"

    # Failed with exit_code=0, exit_code=2, timed_out, unknown_exit, cancelled
    for idx, (st, extra, expected_step) in enumerate(
        [
            ("failed", {"exit_code": 0}, "❌ **Failed** (exit code 0)"),
            ("failed", {"exit_code": 2}, "❌ **Failed** (exit code 2)"),
            ("timed_out", {}, "❌ **Timed out**"),
            ("unknown_exit", {}, "❌ **Interrupted**"),
            ("cancelled", {}, "🛑 **Cancelled**"),
        ]
    ):
        jid = f"dt-var-{idx}"
        forge_mod._write_job_meta(
            jid,
            {
                "task_id": jid,
                "name": f"Variant {idx}",
                "command": "echo hidden",
                "channel": "zero-ops",
                "cwd": "/workspace",
                "status": st,
                "start_time": now - 20.0,
                "end_time": now,
                "duration_seconds": 20.0,
                **extra,
            },
            db_path=db_path,
        )
        p = forge_mod.render_job_widget_v2_payload(jid, db_path=db_path, now=now)
        texts = [c["content"] for c in p["components"][0]["components"] if c["type"] == 10]
        assert texts[1] == expected_step
        assert not any("hidden" in t for t in texts)

    # Stale checklist detector recognizes polished active & terminal detached job cards
    cutoff = now - 3600.0
    expired_iso = datetime.fromtimestamp(now - 3700.0, tz=UTC).isoformat()
    orphan_iso = datetime.fromtimestamp(now - 7300.0, tz=UTC).isoformat()

    def _as_msg(payload: dict, ts_iso: str) -> dict:
        return {
            "id": "88000001",
            "timestamp": ts_iso,
            "author": {"bot": True},
            "pinned": False,
            "embeds": [],
            "components": payload["components"],
        }

    assert forge_mod.is_stale_forge_checklist_card(_as_msg(run_payload, expired_iso), cutoff, now) is False
    assert forge_mod.is_stale_forge_checklist_card(_as_msg(run_payload, orphan_iso), cutoff, now) is True

    for term_id in ("dt-var-1", "dt-var-4"):
        tp = forge_mod.render_job_widget_v2_payload(term_id, db_path=db_path, now=now)
        assert forge_mod.is_stale_forge_checklist_card(_as_msg(tp, expired_iso), cutoff, now) is True

    # Completed job card is also recognized as terminal by stale checklist detector
    comp_id = "dt-var-comp"
    forge_mod._write_job_meta(
        comp_id,
        {
            "task_id": comp_id,
            "name": "Done Job",
            "command": "true",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 10.0,
            "end_time": now,
            "duration_seconds": 10.0,
        },
        db_path=db_path,
    )
    cp = forge_mod.render_job_widget_v2_payload(comp_id, db_path=db_path, now=now)
    assert forge_mod.is_stale_forge_checklist_card(_as_msg(cp, expired_iso), cutoff, now) is True


def test_extract_v2_push_preview_and_build_card_preview_helpers() -> None:
    # Section (9) -> TextDisplay (10), leading empty lines, malformed entries, markdown & link unwrapping
    payload_section = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "components": [
            "malformed-entry",
            {
                "type": 17,
                "components": [
                    {
                        "type": 9,
                        "components": [
                            {
                                "type": 10,
                                "content": "\n  \n## **Build** `snake_case_mod` *v2* __ok__ ~~old~~ [PR #9](<https://example.com/9>)\n-# subtitle",
                            }
                        ],
                    }
                ],
            },
        ],
    }
    assert forge_mod._extract_v2_push_preview(payload_section) == "Build snake_case_mod v2 ok old PR 9"

    # Direct TextDisplay (10) with -# prefix and 120-char truncation without trailing whitespace before '...'
    long_words = " ".join(["alpha"] * 30)
    payload_direct = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "components": [
            {"type": 17, "components": [{"type": 10, "content": f"-#   {long_words}\nsecond line"}]},
        ],
    }
    extracted = forge_mod._extract_v2_push_preview(payload_direct)
    assert len(extracted) <= 120
    assert extracted.endswith("...")
    assert not extracted[:-3].endswith(" ")
    assert not extracted.startswith("-#")

    # _build_forge_card_push_preview strips markdown, avoids trailing ': ' on empty title, and caps at 120 chars
    assert (
        forge_mod._build_forge_card_push_preview("FORGE Build", "## **Fix** `auth` [Doc](<https://example.com>)")
        == "FORGE Build: Fix auth Doc"
    )
    assert forge_mod._build_forge_card_push_preview("FORGE Build", "   **   ") == "FORGE Build"
    long_card = forge_mod._build_forge_card_push_preview("Background Job", "word " * 40)
    assert len(long_card) <= 120
    assert long_card.endswith("...")
    assert not long_card[:-3].endswith(" ")


def test_post_forge_channel_message_bot_token_two_step_and_legacy_single_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_bot_preview.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)

    posts: list[tuple[str, dict | None, dict]] = []
    patches: list[tuple[str, dict | None, dict]] = []
    deletes: list[str] = []

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    def fake_post(url: str, headers: dict | None = None, json: dict | None = None, timeout: int = 10) -> _Resp:
        posts.append((url, headers, dict(json or {})))
        return _Resp(200, {"id": str(5000 + len(posts))})

    def fake_patch(url: str, headers: dict | None = None, json: dict | None = None, timeout: int = 10) -> _Resp:
        patches.append((url, headers, dict(json or {})))
        return _Resp(200, {})

    def fake_delete(url: str, headers: dict | None = None, timeout: int = 10) -> _Resp:
        deletes.append(url)
        return _Resp(204)

    monkeypatch.setattr(forge_mod.requests, "post", fake_post)
    monkeypatch.setattr(forge_mod.requests, "patch", fake_patch)
    monkeypatch.setattr(forge_mod.requests, "delete", fake_delete)

    v2_payload = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "content": "",
        "embeds": [],
        "components": [{"type": 17, "accent_color": 0x7AA2F7, "components": [{"type": 10, "content": "## Card"}]}],
    }
    msg_id = forge_mod._post_forge_channel_message(
        v2_payload,
        forge_mod.FORGE_CHANNEL_ID,
        token="bot-tok",
        db_path=db_path,
        preview_text="FORGE Build: @everyone Check",
    )
    assert msg_id == 5001
    assert len(posts) == 1
    assert len(patches) == 1
    assert deletes == []

    expected_headers = {"Authorization": "Bot bot-tok", "Content-Type": "application/json"}
    assert posts[0][0] == f"https://discord.com/api/v10/channels/{forge_mod.FORGE_CHANNEL_ID}/messages"
    assert posts[0][1] == expected_headers
    assert posts[0][2] == {
        "content": "FORGE Build: @everyone Check",
        "allowed_mentions": {"parse": []},
    }

    assert patches[0][0] == f"https://discord.com/api/v10/channels/{forge_mod.FORGE_CHANNEL_ID}/messages/5001"
    assert patches[0][1] == expected_headers
    assert patches[0][2]["content"] is None
    assert patches[0][2]["embeds"] == []
    assert patches[0][2]["attachments"] == []
    assert patches[0][2]["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG
    assert patches[0][2]["components"] == v2_payload["components"]

    # Non-V2 legacy embed posts directly in a single POST without PATCH
    legacy_payload = {"content": "", "embeds": [{"title": "Legacy Embed", "color": 0x7AA2F7}]}
    legacy_id = forge_mod._post_forge_channel_message(
        legacy_payload,
        forge_mod.FORGE_CHANNEL_ID,
        token="bot-tok",
        db_path=db_path,
        preview_text="Should Be Ignored",
    )
    assert legacy_id == 5002
    assert len(posts) == 2
    assert len(patches) == 1
    assert posts[1][2] == legacy_payload


def test_post_forge_channel_message_patch_failure_deletes_and_falls_back_to_direct_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_patch_fallback.db"
    forge_mod.init_forge_db(db_path)

    class _Resp:
        def __init__(self, status_code: int, body: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}

        def json(self) -> dict:
            return self._body

    # 1. Webhook: Step 2 PATCH returns 400 -> DELETE preview -> direct V2 POST with ?wait=true&with_components=true
    monkeypatch.setattr(
        forge_mod,
        "_get_vulcan_webhook",
        lambda db_path=None, forge_channel_id=None: {"id": "555", "token": "sec-tok", "name": "Vulcan"},
    )
    wh_posts: list[tuple[str, dict]] = []
    wh_deletes: list[str] = []

    def wh_post(url: str, json: dict | None = None, timeout: int = 10) -> _Resp:
        wh_posts.append((url, dict(json or {})))
        return _Resp(200, {"id": str(6000 + len(wh_posts))})

    def wh_patch(url: str, json: dict | None = None, timeout: int = 10) -> _Resp:
        return _Resp(400)

    def wh_delete(url: str, timeout: int = 10) -> _Resp:
        wh_deletes.append(url)
        return _Resp(204)

    monkeypatch.setattr(forge_mod.requests, "post", wh_post)
    monkeypatch.setattr(forge_mod.requests, "patch", wh_patch)
    monkeypatch.setattr(forge_mod.requests, "delete", wh_delete)

    v2_payload = {
        "flags": forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG,
        "content": "",
        "embeds": [],
        "components": [{"type": 17, "accent_color": 0x7AA2F7, "components": [{"type": 10, "content": "Hello"}]}],
    }
    wh_msg_id = forge_mod._post_forge_channel_message(v2_payload, forge_mod.FORGE_CHANNEL_ID, token="bot-tok", db_path=db_path)
    assert wh_msg_id == 6002
    assert wh_deletes == ["https://discord.com/api/v10/webhooks/555/sec-tok/messages/6001"]
    assert wh_posts[0][0] == "https://discord.com/api/v10/webhooks/555/sec-tok?wait=true"
    assert wh_posts[1][0] == "https://discord.com/api/v10/webhooks/555/sec-tok?wait=true&with_components=true"
    assert wh_posts[1][1]["username"] == "Vulcan"
    assert wh_posts[1][1]["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG

    # 2. Bot token: Step 2 PATCH raises exception -> DELETE preview -> direct V2 POST
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda db_path=None, forge_channel_id=None: None)
    bot_posts: list[tuple[str, dict | None, dict]] = []
    bot_deletes: list[tuple[str, dict | None]] = []

    def bot_post(url: str, headers: dict | None = None, json: dict | None = None, timeout: int = 10) -> _Resp:
        bot_posts.append((url, headers, dict(json or {})))
        return _Resp(200, {"id": str(7000 + len(bot_posts))})

    def bot_patch(url: str, headers: dict | None = None, json: dict | None = None, timeout: int = 10) -> _Resp:
        raise RuntimeError("transient patch timeout")

    def bot_delete(url: str, headers: dict | None = None, timeout: int = 10) -> _Resp:
        bot_deletes.append((url, headers))
        return _Resp(204)

    monkeypatch.setattr(forge_mod.requests, "post", bot_post)
    monkeypatch.setattr(forge_mod.requests, "patch", bot_patch)
    monkeypatch.setattr(forge_mod.requests, "delete", bot_delete)

    bot_msg_id = forge_mod._post_forge_channel_message(v2_payload, forge_mod.FORGE_CHANNEL_ID, token="bot-tok", db_path=db_path)
    assert bot_msg_id == 7002
    expected_headers = {"Authorization": "Bot bot-tok", "Content-Type": "application/json"}
    assert bot_deletes == [(f"https://discord.com/api/v10/channels/{forge_mod.FORGE_CHANNEL_ID}/messages/7001", expected_headers)]
    assert len(bot_posts) == 2
    assert bot_posts[1][1] == expected_headers
    assert bot_posts[1][2]["flags"] == forge_mod.DISCORD_IS_COMPONENTS_V2_FLAG


def test_post_or_update_build_and_job_widgets_pass_explicit_push_preview_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_widget_previews.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "bot-tok")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)
    monkeypatch.setattr(forge_mod, "_resolve_agent_avatar_url", lambda *a, **kw: None)

    captured: list[str | None] = []

    def fake_post(payload: dict, **kw: object) -> int:
        captured.append(kw.get("preview_text"))  # type: ignore[arg-type]
        return 88000 + len(captured)

    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    # Build with markdown title
    build_id = "fg-prev-build"
    _insert_test_build(db_path, build_id, forge_message_id=None)
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE forge_builds SET title = ? WHERE id = ?",
            ("**Add** `Plain-Text` Push Preview", build_id),
        )
    assert forge_mod.post_or_update_build_widget(build_id, db_path=db_path) == 88001
    assert captured[0] == "FORGE Build: Add Plain-Text Push Preview"

    # Build with empty title falls back to build_id
    empty_title_id = "fg-prev-empty"
    _insert_test_build(db_path, empty_title_id, forge_message_id=None)
    with forge_mod.get_db_connection(db_path) as conn:
        conn.execute("UPDATE forge_builds SET title = '' WHERE id = ?", (empty_title_id,))
    assert forge_mod.post_or_update_build_widget(empty_title_id, db_path=db_path) == 88002
    assert captured[1] == f"FORGE Build: {empty_title_id}"

    # Detached job passes Background Job: <name>
    task_id = "dt-prev-job"
    forge_mod._write_job_meta(
        task_id,
        {
            "task_id": task_id,
            "name": "## Nightly **Sync**",
            "command": "echo hi",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "running",
            "start_time": time.time() - 5.0,
        },
        db_path=db_path,
    )
    assert forge_mod.post_or_update_job_widget(task_id, db_path=db_path) == 88003
    assert captured[2] == "Background Job: Nightly Sync"


def test_render_job_widget_v2_notify_on_success_origin_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_v2_notify_fallback.db"
    forge_mod.init_forge_db(db_path)
    tasks_dir = tmp_path / "tasks"
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tasks_dir)
    now = 1_760_012_000.0

    # notify_on_success=True with no explicit summary -> mentions origin channel
    notify_id = "dt-notify-true"
    notify_dir = tasks_dir / notify_id
    notify_dir.mkdir(parents=True, exist_ok=True)
    notify_log = notify_dir / "run.log"
    notify_log.write_text("SUMMARY skipped: 0 []\nDiagnostic output only\n", encoding="utf-8")
    forge_mod._write_job_meta(
        notify_id,
        {
            "task_id": notify_id,
            "name": "Nightly Audit",
            "command": "python3 tools/audit.py",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "notify_on_success": True,
            "start_time": now - 15.0,
            "end_time": now,
            "duration_seconds": 15.0,
            "log_file": str(notify_log),
        },
        db_path=db_path,
    )
    notify_payload = forge_mod.render_job_widget_v2_payload(notify_id, db_path=db_path, now=now)
    notify_texts = [c["content"] for c in notify_payload["components"][0]["components"] if c["type"] == 10]
    assert notify_texts[1] == f"✅ Finished cleanly. Summary posted in <#{forge_mod.ZERO_OPS_CHANNEL_ID}>."

    # notify_on_success=False (or omitted) with no explicit summary -> silent fallback
    silent_id = "dt-notify-false"
    forge_mod._write_job_meta(
        silent_id,
        {
            "task_id": silent_id,
            "name": "Silent Audit",
            "command": "python3 tools/audit.py",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "notify_on_success": False,
            "start_time": now - 10.0,
            "end_time": now,
            "duration_seconds": 10.0,
            "log_file": str(notify_log),
        },
        db_path=db_path,
    )
    silent_payload = forge_mod.render_job_widget_v2_payload(silent_id, db_path=db_path, now=now)
    silent_texts = [c["content"] for c in silent_payload["components"][0]["components"] if c["type"] == 10]
    assert silent_texts[1] == "✅ Finished cleanly."

    omitted_id = "dt-notify-omitted"
    forge_mod._write_job_meta(
        omitted_id,
        {
            "task_id": omitted_id,
            "name": "Omitted Notify Audit",
            "command": "python3 tools/audit.py",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 10.0,
            "end_time": now,
            "duration_seconds": 10.0,
            "log_file": str(notify_log),
        },
        db_path=db_path,
    )
    omitted_payload = forge_mod.render_job_widget_v2_payload(omitted_id, db_path=db_path, now=now)
    omitted_texts = [c["content"] for c in omitted_payload["components"][0]["components"] if c["type"] == 10]
    assert omitted_texts[1] == "✅ Finished cleanly."


def test_update_job_completion_summary_persistence_and_widget_patching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "forge_completion_writeback.db"
    forge_mod.init_forge_db(db_path)
    monkeypatch.setattr(forge_mod, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(forge_mod, "_get_discord_token", lambda for_forge_channel=True: "bot-tok")
    monkeypatch.setattr(forge_mod, "_get_vulcan_webhook", lambda **kw: None)
    monkeypatch.setattr(forge_mod, "_resolve_agent_avatar_url", lambda *a, **kw: None)

    now = 1_760_015_000.0
    patch_calls: list[tuple[int, dict]] = []
    post_calls: list[dict] = []

    def fake_patch(msg_id: int, payload: dict, **kw: object) -> tuple[bool, int]:
        patch_calls.append((msg_id, payload))
        return True, 200

    def fake_post(payload: dict, **kw: object) -> int:
        post_calls.append(payload)
        return 999888

    monkeypatch.setattr(forge_mod, "_patch_forge_channel_message", fake_patch)
    monkeypatch.setattr(forge_mod, "_post_forge_channel_message", fake_post)

    # 1. Missing or non-completed jobs return False without mutating or calling Discord
    assert forge_mod.update_job_completion_summary("dt-missing", summary="Done", db_path=db_path) is False

    running_id = "dt-running-wb"
    forge_mod._write_job_meta(
        running_id,
        {
            "task_id": running_id,
            "name": "Running Job",
            "command": "sleep 5",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "running",
            "start_time": now - 5.0,
            "forge_message_id": 111222,
        },
        db_path=db_path,
    )
    assert forge_mod.update_job_completion_summary(running_id, summary="Should ignore", db_path=db_path) is False
    assert len(patch_calls) == 0
    assert len(post_calls) == 0

    # 2. Empty/whitespace summary and invalid URL return False
    comp_id = "dt-comp-wb"
    forge_mod._write_job_meta(
        comp_id,
        {
            "task_id": comp_id,
            "name": "Storage Audit",
            "command": "python3 tools/audit.py",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "notify_on_success": True,
            "start_time": now - 30.0,
            "end_time": now,
            "duration_seconds": 30.0,
            "forge_message_id": 444555,
        },
        db_path=db_path,
    )
    assert (
        forge_mod.update_job_completion_summary(
            comp_id,
            summary="   \n  ",
            summary_url="ftp://invalid.example.com/msg",
            db_path=db_path,
        )
        is False
    )
    assert len(patch_calls) == 0

    # 3. Valid summary + summary_url persists, caps/normalizes whitespace, and patches existing card in-place
    long_headline = "  Completed   nightly   storage   audit   across   " + ("x " * 140)
    jump_url = "https://discord.com/channels/100/200/300"
    assert (
        forge_mod.update_job_completion_summary(
            comp_id,
            summary=long_headline,
            summary_url=f"  {jump_url}  ",
            db_path=db_path,
        )
        is True
    )
    updated_meta = forge_mod._read_job_meta(comp_id, db_path=db_path)
    assert updated_meta is not None
    assert len(updated_meta["summary"]) <= 260
    assert updated_meta["summary"].endswith("...")
    assert "  " not in updated_meta["summary"]
    assert updated_meta["summary_url"] == jump_url
    assert len(patch_calls) == 1
    assert patch_calls[0][0] == 444555
    assert len(post_calls) == 0
    patched_texts = [c["content"] for c in patch_calls[0][1]["components"][0]["components"] if c["type"] == 10]
    assert f"[View Summary](<{jump_url}>)" in patched_texts[0]
    assert patched_texts[1] == f"✅ {updated_meta['summary']}"

    # 4. Completed job without forge_message_id persists metadata but NEVER posts a new card
    no_widget_id = "dt-comp-no-widget"
    forge_mod._write_job_meta(
        no_widget_id,
        {
            "task_id": no_widget_id,
            "name": "No Widget Job",
            "command": "true",
            "channel": "zero-ops",
            "cwd": "/workspace",
            "status": "completed",
            "start_time": now - 5.0,
            "end_time": now,
            "duration_seconds": 5.0,
        },
        db_path=db_path,
    )
    assert (
        forge_mod.update_job_completion_summary(
            no_widget_id,
            summary="  Clean  one-line  briefing  ",
            summary_url=jump_url,
            db_path=db_path,
        )
        is True
    )
    no_widget_meta = forge_mod._read_job_meta(no_widget_id, db_path=db_path)
    assert no_widget_meta is not None
    assert no_widget_meta["summary"] == "Clean one-line briefing"
    assert no_widget_meta["summary_url"] == jump_url
    assert len(patch_calls) == 1
    assert len(post_calls) == 0
