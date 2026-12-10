"""Unit tests for BRIEF pure-Python watchdog and operator CLI."""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any, Self

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief import cli, watchdog
from tools.brief.config import (
    DEFAULT_CHANNEL_ID,
    BriefConfig,
    is_kill_switch_active,
    set_kill_switch,
    touch_heartbeat,
)
from tools.brief.queue import BriefQueue
from tools.brief.watchdog import (
    BriefTypingHeartbeat,
    _generate_brief_avatar_png_pure,
    check_brief_health,
    clear_webhook_cache,
    dispatch_brief_discord_message,
    generate_brief_avatar_png,
    post_brief_alert,
    resolve_or_create_brief_webhook,
    run_watchdog,
    send_brief_typing_indicator,
    set_brief_webhook_avatar,
)


def _make_cfg(tmp_path: Path, *, dry_run: bool = True) -> BriefConfig:
    return BriefConfig(
        allowlisted_emails=["owner@example.com"],
        gmail_interval_seconds=120,
        calendar_interval_seconds=300,
        router_interval_seconds=15,
        dry_run=dry_run,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )


def test_check_brief_health_stale_and_corrupt_heartbeats(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    now = 1795500000.0
    # Router has a 60s minimum floor (3x 60s = 180s) so 30-90s LLM turns never false-alarm.
    touch_heartbeat(cfg.heartbeats_dir, "router", now=now - 180.0)
    # Also verify .ts heartbeat files are supported alongside .hb.
    cfg.heartbeats_dir.mkdir(parents=True, exist_ok=True)
    (cfg.heartbeats_dir / "gmail_watcher.ts").write_text(f"{now - 361.0}\n", encoding="utf-8")
    (cfg.heartbeats_dir / "calendar_watcher.ts").write_text("not-a-float\n", encoding="utf-8")

    health = check_brief_health(cfg, queue, now=now)
    assert health["healthy"] is False
    assert health["heartbeats"]["router"]["status"] == "ok"
    assert health["stale_heartbeats"] == ["gmail_watcher"]
    assert health["corrupt_heartbeats"] == ["calendar_watcher"]
    assert "PT" in health["checked_at_pt"]

    # Fix both heartbeats -> healthy.
    (cfg.heartbeats_dir / "gmail_watcher.ts").write_text(f"{now - 100.0}\n", encoding="utf-8")
    (cfg.heartbeats_dir / "calendar_watcher.ts").write_text(f"{now - 200.0}\n", encoding="utf-8")
    healthy_report = check_brief_health(cfg, queue, now=now)
    assert healthy_report["healthy"] is True
    assert healthy_report["stale_heartbeats"] == []
    assert healthy_report["corrupt_heartbeats"] == []


def test_check_brief_health_missing_expected_and_failed_events(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    # Cursor exists but gmail_watcher heartbeat is missing -> flagged.
    cfg.cursors_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.cursors_path.write_text(json.dumps({"gmail_history_id": "12345"}), encoding="utf-8")

    # Enqueue and permanently fail an event.
    ev_id = queue.enqueue_event(
        source="gmail",
        key="thread-fail-1",
        target_tag="intake/gmail/thread-fail-1",
        external_id="msg-fail-1",
        sender="someone@example.com",
        body="test failure",
        received_at=1795499000.0,
    )
    assert ev_id is not None
    claimed = queue.claim_next_event(now=1795499100.0)
    assert claimed is not None
    outcome = queue.mark_failed_or_retry(ev_id, "agy timeout", max_retries=1, now=1795499200.0)
    assert outcome == "failed"

    health = check_brief_health(cfg, queue, now=1795499300.0)
    assert health["healthy"] is False
    assert "gmail_watcher" in health["missing_heartbeats"]
    assert health["failed_count"] == 1
    assert health["failed_events"][0]["id"] == ev_id


def test_post_brief_alert_dry_run_cooldown_and_formatting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_path = tmp_path / "watchdog_alert_state.json"

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("dry_run=True must not perform network I/O")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    t0 = 1795500000.0
    assert (
        post_brief_alert(
            "Alert with link https://example.com/status",
            dry_run=True,
            state_path=state_path,
            cooldown_seconds=1800,
            now=t0,
        )
        is True
    )
    # Identical alert within cooldown_seconds is suppressed.
    assert (
        post_brief_alert(
            "Alert with link https://example.com/status",
            dry_run=True,
            state_path=state_path,
            cooldown_seconds=1800,
            now=t0 + 600.0,
        )
        is False
    )
    # Distinct alert is sent immediately.
    assert (
        post_brief_alert(
            "Different alert",
            dry_run=True,
            state_path=state_path,
            cooldown_seconds=1800,
            now=t0 + 600.0,
        )
        is True
    )
    # Original alert fires again once cooldown expires.
    assert (
        post_brief_alert(
            "Alert with link https://example.com/status",
            dry_run=True,
            state_path=state_path,
            cooldown_seconds=1800,
            now=t0 + 1801.0,
        )
        is True
    )


def test_post_brief_alert_live_discord_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    state_path = tmp_path / "watchdog_alert_state.json"
    captured: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
        headers = {k.lower(): v for k, v in req.header_items()}
        captured.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "headers": headers,
                "body": json.loads(req.data.decode("utf-8")) if req.data else None,
                "timeout": timeout,
            }
        )
        if req.get_method() == "GET":
            return _FakeResp(
                [
                    {"id": "111", "type": 2, "name": "BRIEF"},
                    {"id": "777", "type": 1, "name": "brief", "token": "wh-alert-tok"},
                ]
            )
        return _FakeResp({"id": "999"})

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    try:
        long_msg = "Check https://example.com/runbook " + ("x" * 2200)
        sent = post_brief_alert(
            long_msg,
            channel_id=DEFAULT_CHANNEL_ID,
            dry_run=False,
            state_path=state_path,
            cooldown_seconds=1800,
            now=1795500000.0,
        )
        assert sent is True
        assert len(captured) == 2
        assert captured[0]["method"] == "GET"
        assert captured[0]["url"] == f"https://discord.com/api/v10/channels/{DEFAULT_CHANNEL_ID}/webhooks"
        assert captured[0]["headers"]["authorization"] == "Bot test-bot-token"

        req_info = captured[1]
        assert req_info["method"] == "POST"
        assert req_info["url"] == "https://discord.com/api/v10/webhooks/777/wh-alert-tok?wait=true"
        assert "authorization" not in req_info["headers"]
        assert req_info["body"]["username"] == "BRIEF"
        content = req_info["body"]["content"]
        assert "<https://example.com/runbook>" in content
        assert len(content) <= 1900

        state_text = state_path.read_text(encoding="utf-8")
        assert "wh-alert-tok" not in state_text
        assert "webhooks/777" not in state_text
    finally:
        clear_webhook_cache()


def test_discord_webhook_resolution_cache_override_retry_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _http_err(url: str, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(b"{}"))

    try:
        # 1. Auto-create when GET returns empty, then reuse in-memory cache on 2nd call
        calls_1: list[tuple[str, str]] = []

        def _urlopen_create(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            method = req.get_method()
            calls_1.append((method, req.full_url))
            if method == "GET":
                return _FakeResp([])
            if method == "POST" and req.full_url.endswith("/webhooks"):
                assert json.loads(req.data.decode("utf-8")) == {"name": "BRIEF"}
                return _FakeResp({"id": "wh-new-1", "token": "tok-new-1"})
            return _FakeResp({"id": "msg-1"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_create)
        assert dispatch_brief_discord_message(12345, "hello 1", secrets_path=None) is True
        assert dispatch_brief_discord_message(12345, "hello 2", secrets_path=None) is True
        assert [m for m, _ in calls_1] == ["GET", "POST", "POST", "POST"]
        assert calls_1[2][1] == "https://discord.com/api/v10/webhooks/wh-new-1/tok-new-1?wait=true"
        assert calls_1[3][1] == "https://discord.com/api/v10/webhooks/wh-new-1/tok-new-1?wait=true"

        # 2. HTTP 404 on stale cached webhook evicts cache, recreates webhook, and retries once
        calls_2: list[tuple[str, str]] = []

        def _urlopen_404_retry(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            method = req.get_method()
            calls_2.append((method, req.full_url))
            if method == "POST" and "/webhooks/wh-new-1/" in req.full_url:
                raise _http_err(req.full_url, 404)
            if method == "GET":
                return _FakeResp([])
            if method == "POST" and req.full_url.endswith("/webhooks"):
                return _FakeResp({"id": "wh-recreated-2", "token": "tok-recreated-2"})
            return _FakeResp({"id": "msg-2"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_404_retry)
        assert dispatch_brief_discord_message(12345, "retry me", secrets_path=None) is True
        assert calls_2 == [
            ("POST", "https://discord.com/api/v10/webhooks/wh-new-1/tok-new-1?wait=true"),
            ("GET", "https://discord.com/api/v10/channels/12345/webhooks"),
            ("POST", "https://discord.com/api/v10/channels/12345/webhooks"),
            ("POST", "https://discord.com/api/v10/webhooks/wh-recreated-2/tok-recreated-2?wait=true"),
        ]

        # 3. HTTP 403 on webhook lookup falls back gracefully to bot-token /channels/{id}/messages
        clear_webhook_cache()
        calls_3: list[tuple[str, str]] = []

        def _urlopen_403_fallback(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            method = req.get_method()
            calls_3.append((method, req.full_url))
            if method == "GET" and req.full_url.endswith("/webhooks"):
                raise _http_err(req.full_url, 403)
            return _FakeResp({"id": "msg-bot-fallback"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_403_fallback)
        assert dispatch_brief_discord_message(12345, "fallback", secrets_path=None) is True
        assert calls_3 == [
            ("GET", "https://discord.com/api/v10/channels/12345/webhooks"),
            ("POST", "https://discord.com/api/v10/channels/12345/messages"),
        ]

        # 4. BRIEF_DISCORD_WEBHOOK_URL override from secrets_path / env bypasses GET/POST creation
        clear_webhook_cache()
        secrets_file = tmp_path / "env.json"
        secrets_file.write_text(
            json.dumps(
                {
                    "BRIEF_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/static-1/static-tok",
                }
            ),
            encoding="utf-8",
        )
        calls_4: list[tuple[str, str]] = []

        def _urlopen_override(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            calls_4.append((req.get_method(), req.full_url))
            return _FakeResp({"id": "msg-override"})

        monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_override)
        assert dispatch_brief_discord_message(12345, "via secret override", secrets_path=secrets_file) is True
        assert calls_4 == [
            ("POST", "https://discord.com/api/webhooks/static-1/static-tok?wait=true"),
        ]

        # Invalid override is ignored
        monkeypatch.setenv("BRIEF_DISCORD_WEBHOOK_URL", "https://evil.example.com/webhooks/1/2")
        assert resolve_or_create_brief_webhook(12345, bot_token="", secrets_path=None) is None

        # 5. run_watchdog passes config webhook identity and writes zero credentials into state_dir
        clear_webhook_cache()
        monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")
        wd_calls: list[tuple[str, str, Any]] = []

        def _urlopen_wd(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            wd_calls.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET":
                return _FakeResp([{"id": "wh-wd", "type": 1, "name": "BRIEF Watchdog", "token": "tok-wd"}])
            return _FakeResp({"id": "msg-wd"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wd)
        cfg = _make_cfg(tmp_path / "wd_live", dry_run=False)
        cfg.webhook_name = "BRIEF Watchdog"
        cfg.webhook_avatar_url = "https://example.com/wd.png"
        queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
        queue.init_db()
        t0 = 1795500000.0
        touch_heartbeat(cfg.heartbeats_dir, "router", now=t0 - 500.0)

        wd_res = run_watchdog(cfg, queue, dry_run=False, now=t0, secrets_path=None)
        assert wd_res["healthy"] is False
        assert wd_res["alert_dispatched"] is True
        assert len(wd_calls) == 2
        assert wd_calls[1][1] == "https://discord.com/api/v10/webhooks/wh-wd/tok-wd?wait=true"
        assert wd_calls[1][2]["username"] == "BRIEF Watchdog"
        assert wd_calls[1][2]["avatar_url"] == "https://example.com/wd.png"

        for path in cfg.state_dir.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                assert "tok-wd" not in text
                assert "webhooks/wh-wd" not in text
    finally:
        clear_webhook_cache()


def test_run_watchdog_dedupes_ongoing_incident_across_minutes(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, dry_run=True)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    t0 = 1795500000.0
    touch_heartbeat(cfg.heartbeats_dir, "router", now=t0 - 200.0)

    first = run_watchdog(cfg, queue, dry_run=True, now=t0)
    assert first["healthy"] is False
    assert first["alert_dispatched"] is True
    assert "router" in str(first["alert_message"])
    assert "PT" in str(first["alert_message"])

    # 60s later, same stale router incident must be suppressed even though PT clock changed.
    second = run_watchdog(cfg, queue, dry_run=True, now=t0 + 60.0)
    assert second["healthy"] is False
    assert second["alert_dispatched"] is False
    assert second["alert_suppressed"] is True

    # Adding a failed event changes the incident fingerprint and alerts immediately.
    ev_id = queue.enqueue_event(
        source="gmail",
        key="thread-new-fail",
        target_tag="intake/gmail/thread-new-fail",
        external_id="msg-new-fail",
        sender="someone@example.com",
        body="boom",
        received_at=t0,
    )
    assert ev_id is not None
    queue.claim_next_event(now=t0)
    queue.mark_failed_or_retry(ev_id, "boom", max_retries=1, now=t0 + 65.0)
    third = run_watchdog(cfg, queue, dry_run=True, now=t0 + 70.0)
    assert third["alert_dispatched"] is True
    assert "Failed queue events: 1" in str(third["alert_message"])


def test_cli_kill_switch_preserves_queue_and_blocks_poll_once(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    cfg = BriefConfig(state_dir=state_dir, memory_dir=memory_dir)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=["owner@example.com"])
    queue.init_db()
    ev_id = queue.enqueue_event(
        source="gmail",
        key="thread-ks",
        target_tag="intake/gmail/thread-ks",
        external_id="msg-ks-1",
        sender="owner@example.com",
        body="Please keep me queued",
        received_at=1795500000.0,
    )
    assert ev_id is not None

    rc = cli.main(
        [
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "kill-switch",
            "on",
            "--reason",
            "maintenance",
        ]
    )
    assert rc == 0
    assert is_kill_switch_active(cfg) is True
    assert queue.get_queue_stats()["pending"] == 1
    capsys.readouterr()

    def _forbid_poll(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("poll-once must not poll watchers when kill switch is active")

    monkeypatch.setattr(cli.GmailWatcher, "poll_once", _forbid_poll)
    monkeypatch.setattr(cli.CalendarWatcher, "poll_once", _forbid_poll)

    rc_poll = cli.main(
        [
            "poll-once",
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "--source",
            "all",
            "--dry-run",
        ]
    )
    assert rc_poll == 0
    assert "kill switch is active" in capsys.readouterr().out.lower()

    rc_off = cli.main(
        ["--state-dir", str(state_dir), "--memory-dir", str(memory_dir), "kill-switch", "off"]
    )
    assert rc_off == 0
    assert is_kill_switch_active(cfg) is False
    assert queue.get_queue_stats()["pending"] == 1


def test_cli_morning_brief_route_once_status_watchdog_and_replay(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"

    # Enqueue morning-brief + daily-review via CLI (both should succeed; second morning-brief is dup).
    assert cli.main(["--state-dir", str(state_dir), "--memory-dir", str(memory_dir), "morning-brief"]) == 0
    first_mb = json.loads(capsys.readouterr().out)
    assert first_mb["event_id"] is not None
    assert first_mb["duplicate"] is False

    assert cli.main(["--state-dir", str(state_dir), "--memory-dir", str(memory_dir), "morning-brief"]) == 0
    second_mb = json.loads(capsys.readouterr().out)
    assert second_mb["event_id"] is None
    assert second_mb["duplicate"] is True

    assert cli.main(["--state-dir", str(state_dir), "--memory-dir", str(memory_dir), "daily-review"]) == 0
    review_out = json.loads(capsys.readouterr().out)
    assert review_out["event_id"] is not None

    # Drain all pending events with route-once --dry-run.
    assert (
        cli.main(
            [
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "route-once",
                "--dry-run",
            ]
        )
        == 0
    )
    routed = json.loads(capsys.readouterr().out)
    assert routed["processed"] == 2
    assert {item["tag"] for item in routed["outcomes"]} == {"timer/morning-brief", "internal/review"}

    # Check status --json reports queue stats, sessions, cursors, kill_switch, and health.
    assert (
        cli.main(
            [
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "status",
                "--json",
            ]
        )
        == 0
    )
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["queue"]["done"] == 2
    assert status_payload["queue"]["pending"] == 0
    assert len(status_payload["sessions"]) == 2
    assert status_payload["kill_switch"]["active"] is False
    assert status_payload["cursors"]["exists"] is False
    assert status_payload["health"]["healthy"] is True

    # Run watchdog --dry-run.
    assert (
        cli.main(
            [
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "watchdog",
                "--dry-run",
            ]
        )
        == 0
    )
    wd_payload = json.loads(capsys.readouterr().out)
    assert wd_payload["healthy"] is True
    assert wd_payload["alert_dispatched"] is False

    # Run replay command.
    assert cli.main(["replay"]) == 0
    replay_out = capsys.readouterr().out
    assert "Overall: PASS" in replay_out


def test_cli_gate_status_mint_oauth_urls_and_exchange_oauth_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    from tools.brief.actions import READONLY_OAUTH_SCOPES, WRITE_OAUTH_SCOPES

    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    readonly_tok = secrets_dir / "brief_readonly_token.json"
    write_tok = secrets_dir / "brief_write_token.json"
    oauth_client = secrets_dir / "google_oauth.json"
    oauth_client.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "cli-test-client.apps.googleusercontent.com",
                    "client_secret": "CLI_TEST_CLIENT_SECRET_DO_NOT_LEAK",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )

    cfg_path = memory_dir / "config.toml"
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "\n".join(
            [
                "[oauth]",
                f'readonly_token_path = "{readonly_tok}"',
                "allow_shared_readonly_fallback = false",
                "",
                "[gate]",
                f'write_token_path = "{write_tok}"',
                "allow_shared_oauth_fallback = false",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # 1. gate-status before token files exist
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "gate-status",
                "--json",
            ]
        )
        == 0
    )
    gs_json = json.loads(capsys.readouterr().out)
    assert gs_json["readonly_token_configured"] is False
    assert gs_json["readonly_token_path"] == str(readonly_tok)
    assert gs_json["allow_shared_readonly_fallback"] is False
    assert gs_json["write_token_configured"] is False
    assert gs_json["write_token_path"] == str(write_tok)
    assert gs_json["allow_shared_oauth_fallback"] is False

    # 2. mint-oauth-urls includes readonly_token_path and updated WRITE_OAUTH_SCOPES
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "mint-oauth-urls",
                "--oauth-client-path",
                str(oauth_client),
                "--json",
            ]
        )
        == 0
    )
    mint_payload = json.loads(capsys.readouterr().out)
    assert mint_payload["readonly_token_path"] == str(readonly_tok)
    assert mint_payload["write_token_path"] == str(write_tok)
    assert mint_payload["write_scopes"] == WRITE_OAUTH_SCOPES
    assert "gmail.compose" in mint_payload["write_url"]
    assert "CLI_TEST_CLIENT_SECRET_DO_NOT_LEAK" not in json.dumps(mint_payload)

    # 3. exchange-oauth-code for readonly and write roles
    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
        del timeout
        raw_body = req.data.decode("utf-8") if req.data else ""
        if "code=ro-auth-code" in raw_body:
            return _FakeResp(
                {
                    "access_token": "ya29.ro-access",
                    "refresh_token": "RO_REFRESH_SECRET_NEVER_PRINT",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": READONLY_OAUTH_SCOPES,
                }
            )
        if "code=wr-auth-code" in raw_body:
            return _FakeResp(
                {
                    "access_token": "ya29.wr-access",
                    "refresh_token": "WR_REFRESH_SECRET_NEVER_PRINT",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": WRITE_OAUTH_SCOPES,
                }
            )
        if "code=bad-scope-code" in raw_body:
            return _FakeResp(
                {
                    "access_token": "ya29.bad-access",
                    "refresh_token": "BAD_REFRESH",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": f"{WRITE_OAUTH_SCOPES} https://www.googleapis.com/auth/gmail.send",
                }
            )
        raise AssertionError(f"Unexpected token request body: {raw_body}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "exchange-oauth-code",
                "--role",
                "readonly",
                "--code",
                "http://localhost/?code=ro-auth-code&scope=ignored",
                "--oauth-client-path",
                str(oauth_client),
                "--json",
            ]
        )
        == 0
    )
    ro_out = capsys.readouterr().out
    ro_json = json.loads(ro_out)
    assert ro_json["ok"] is True
    assert ro_json["role"] == "readonly"
    assert ro_json["output_path"] == str(readonly_tok)
    assert ro_json["written"] is True
    assert "RO_REFRESH_SECRET_NEVER_PRINT" not in ro_out
    assert "CLI_TEST_CLIENT_SECRET_DO_NOT_LEAK" not in ro_out
    assert readonly_tok.is_file()
    assert (readonly_tok.stat().st_mode & 0o777) == 0o600

    staged_write = tmp_path / "staged" / "brief_write_token.json"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "exchange-oauth-code",
                "--role",
                "write",
                "--code",
                "wr-auth-code",
                "--output",
                str(staged_write),
                "--oauth-client-path",
                str(oauth_client),
            ]
        )
        == 0
    )
    wr_text = capsys.readouterr().out
    assert "BRIEF Google OAuth write token saved" in wr_text
    assert str(staged_write) in wr_text
    assert "WR_REFRESH_SECRET_NEVER_PRINT" not in wr_text
    assert "CLI_TEST_CLIENT_SECRET_DO_NOT_LEAK" not in wr_text
    assert staged_write.is_file()
    assert (staged_write.stat().st_mode & 0o777) == 0o600

    # Copy staged token to configured path and verify gate-status text & JSON reflect both tokens
    write_tok.write_text(staged_write.read_text(encoding="utf-8"), encoding="utf-8")
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "gate-status",
            ]
        )
        == 0
    )
    gs_text = capsys.readouterr().out
    assert f"Read-Only Token: configured ({readonly_tok})" in gs_text
    assert f"Write Token    : configured ({write_tok})" in gs_text

    # 4. Forbidden gmail.send scope fails closed without writing output
    rejected_out = tmp_path / "rejected_write.json"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "exchange-oauth-code",
                "--role",
                "write",
                "--code",
                "bad-scope-code",
                "--output",
                str(rejected_out),
                "--oauth-client-path",
                str(oauth_client),
                "--json",
            ]
        )
        == 1
    )
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    assert "prohibited scope" in err_json["error"].lower()
    assert not rejected_out.exists()

    # 5. Read-only /secrets mount (EROFS) returns graceful --output staging hint without secrets
    def _raise_erofs(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(cli, "exchange_oauth_authorization_code", _raise_erofs)
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "exchange-oauth-code",
                "--role",
                "write",
                "--code",
                "wr-auth-code",
                "--oauth-client-path",
                str(oauth_client),
            ]
        )
        == 1
    )
    captured_ro = capsys.readouterr()
    assert "--output" in captured_ro.err
    assert "read-only" in captured_ro.err.lower()
    assert "CLI_TEST_CLIENT_SECRET_DO_NOT_LEAK" not in captured_ro.err


def test_check_brief_health_without_queue_reads_ro_sqlite_and_spool_counts(
    tmp_path: Path,
) -> None:
    now = 1795500000.0
    cfg = BriefConfig(
        runtime_mode="gate",
        allowlisted_emails=["owner@example.com"],
        gmail_interval_seconds=120,
        calendar_interval_seconds=300,
        router_interval_seconds=15,
        dry_run=True,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )

    # Without spool dirs or inbox.db, counts are omitted and failed_count defaults to 0.
    touch_heartbeat(cfg.heartbeats_dir, "reader", now=now - 20.0)
    touch_heartbeat(cfg.heartbeats_dir, "gate", now=now - 10.0)
    clean_health = check_brief_health(cfg, None, now=now)
    assert clean_health["healthy"] is True
    assert clean_health["runtime_mode"] == "gate"
    assert clean_health["failed_count"] == 0
    assert clean_health["heartbeats"]["reader"]["status"] == "ok"
    assert "outbox_pending_count" not in clean_health
    assert "receipts_pending_count" not in clean_health

    # Create spool dirs (including ignored hidden/.tmp files) + inbox.db with 1 failed event.
    cfg.outbox_pending_dir.mkdir(parents=True, exist_ok=True)
    (cfg.outbox_pending_dir / "001.json").write_text("{}", encoding="utf-8")
    (cfg.outbox_pending_dir / ".002.json.tmp").write_text("{}", encoding="utf-8")
    cfg.receipts_pending_dir.mkdir(parents=True, exist_ok=True)
    (cfg.receipts_pending_dir / "r1.json").write_text("{}", encoding="utf-8")
    (cfg.receipts_pending_dir / "r2.json").write_text("{}", encoding="utf-8")

    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    ev_id = queue.enqueue_event(
        source="gmail",
        key="thread-ro-fail",
        target_tag="intake/gmail/thread-ro-fail",
        external_id="msg-ro-fail-1",
        sender="someone@example.com",
        body="ro check failure",
        received_at=now - 100.0,
    )
    assert ev_id is not None
    assert queue.claim_next_event(now=now - 90.0) is not None
    assert queue.mark_failed_or_retry(ev_id, "ro-err", max_retries=1, now=now - 80.0) == "failed"

    # Stale external reader heartbeat must also be flagged in gate mode.
    touch_heartbeat(cfg.heartbeats_dir, "reader", now=now - 500.0)
    gate_health = check_brief_health(cfg, None, now=now)
    assert gate_health["healthy"] is False
    assert gate_health["failed_count"] == 1
    assert gate_health["failed_events"][0]["id"] == ev_id
    assert "reader" in gate_health["stale_heartbeats"]
    assert gate_health["outbox_pending_count"] == 1
    assert gate_health["receipts_pending_count"] == 2

    # In reader mode, stale gate.hb is ignored while fresh reader.hb stays healthy;
    # corrupt inbox.db falls back safely to failed_count == 0 without raising.
    corrupt_cfg = BriefConfig(
        runtime_mode="reader",
        allowlisted_emails=["owner@example.com"],
        state_dir=tmp_path / "corrupt_state",
        memory_dir=tmp_path / "corrupt_memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    corrupt_cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_cfg.db_path.write_bytes(b"not-a-sqlite-db")
    touch_heartbeat(corrupt_cfg.heartbeats_dir, "reader", now=now - 10.0)
    touch_heartbeat(corrupt_cfg.heartbeats_dir, "gate", now=now - 999.0)
    reader_health = check_brief_health(corrupt_cfg, None, now=now)
    assert reader_health["healthy"] is True
    assert reader_health["failed_count"] == 0
    assert "gate" not in reader_health["heartbeats"]
    assert reader_health["heartbeats"]["reader"]["status"] == "ok"


def test_watchdog_cli_healthcheck_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = memory_dir / "config.toml"
    cfg_path.write_text(
        "[runtime]\nmode = \"reader\"\n[safety]\ndry_run = true\n",
        encoding="utf-8",
    )
    cfg = BriefConfig.load(config_path=cfg_path, state_dir=state_dir, memory_dir=memory_dir)

    now = 1795500000.0
    monkeypatch.setattr(watchdog.time, "time", lambda: now)

    # 1. Healthy reader heartbeat -> exit 0
    touch_heartbeat(cfg.heartbeats_dir, "reader", now=now - 10.0)
    rc_ok = watchdog.main(
        [
            "--healthcheck",
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "--mode",
            "reader",
            "--json",
        ]
    )
    assert rc_ok == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["ok"] is True
    assert ok_payload["healthy"] is True
    assert ok_payload["runtime_mode"] == "reader"

    # 2. Stale reader heartbeat -> exit 1
    touch_heartbeat(cfg.heartbeats_dir, "reader", now=now - 500.0)
    rc_stale = watchdog.main(
        [
            "--healthcheck",
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "--json",
        ]
    )
    assert rc_stale == 1
    stale_payload = json.loads(capsys.readouterr().out)
    assert stale_payload["ok"] is False
    assert stale_payload["healthy"] is False
    assert "reader" in stale_payload["stale_heartbeats"]

    # 3. Kill-switch active -> exit 0 even when heartbeat is stale
    set_kill_switch(cfg, True, reason="maintenance")
    rc_ks = watchdog.main(
        [
            "--healthcheck",
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
        ]
    )
    assert rc_ks == 0
    ks_out = capsys.readouterr().out
    assert "PAUSED" in ks_out

    # 4. Missing explicit config -> exit 1
    rc_missing = watchdog.main(
        [
            "--healthcheck",
            "--config",
            str(tmp_path / "does_not_exist.toml"),
            "--json",
        ]
    )
    assert rc_missing == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False


def test_check_brief_daemon_supervision_across_runtime_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools import bridge_watchdog
    from tools.brief import daemon as brief_daemon
    from tools.brief import queue as brief_queue
    from tools.brief import watchdog as brief_watchdog

    monkeypatch.setattr(bridge_watchdog, "is_vulcan_agent", lambda: False)

    # 1. runtime_mode = "all": supervises local default daemon + opens BriefQueue
    all_mem = tmp_path / "all_mem"
    all_state = tmp_path / "all_state"
    all_mem.mkdir(parents=True, exist_ok=True)
    all_cfg = all_mem / "config.toml"
    all_cfg.write_text('[runtime]\nmode = "all"\n[safety]\ndry_run = true\n', encoding="utf-8")

    all_calls: list[tuple[str, Any]] = []

    def _fake_get_pid_all(cfg: BriefConfig, **kwargs: Any) -> int | None:
        all_calls.append(("get_daemon_pid", kwargs))
        return 1111

    def _fake_ensure_all(cfg: BriefConfig, **kwargs: Any) -> bool:
        all_calls.append(("ensure", kwargs))
        return True

    def _fake_wd_all(cfg: BriefConfig, queue: Any, **kwargs: Any) -> dict[str, Any]:
        all_calls.append(("watchdog", (type(queue).__name__, kwargs)))
        return {"healthy": True, "alert_dispatched": False}

    monkeypatch.setattr(brief_daemon, "get_daemon_pid", _fake_get_pid_all)
    monkeypatch.setattr(brief_daemon, "ensure_brief_daemon_running", _fake_ensure_all)
    monkeypatch.setattr(brief_watchdog, "run_watchdog", _fake_wd_all)

    res_all = bridge_watchdog.check_brief_daemon_supervision(
        auto_heal=True,
        config_path=all_cfg,
        state_dir=all_state,
        memory_dir=all_mem,
    )
    assert res_all["checked"] is True
    assert res_all["status"] == "running"
    assert res_all["runtime_mode"] == "all"
    assert res_all["pid"] == 1111
    assert ("get_daemon_pid", {}) in all_calls
    assert ("watchdog", ("BriefQueue", {"dry_run": False})) in all_calls

    # 2. runtime_mode = "gate": supervises ONLY mode="gate", never opens BriefQueue/inbox.db
    gate_mem = tmp_path / "gate_mem"
    gate_state = tmp_path / "gate_state"
    gate_mem.mkdir(parents=True, exist_ok=True)
    gate_cfg = gate_mem / "config.toml"
    gate_cfg.write_text('[runtime]\nmode = "gate"\n[safety]\ndry_run = true\n', encoding="utf-8")

    gate_pid_seq = iter([None, 2222])
    gate_calls: list[tuple[str, Any]] = []

    def _forbid_queue(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("BriefQueue must not be instantiated in gate/reader supervision mode")

    def _fake_get_pid_gate(cfg: BriefConfig, **kwargs: Any) -> int | None:
        gate_calls.append(("get_daemon_pid", kwargs))
        return next(gate_pid_seq)

    def _fake_ensure_gate(cfg: BriefConfig, **kwargs: Any) -> bool:
        gate_calls.append(("ensure", kwargs))
        return True

    def _fake_wd_gate(cfg: BriefConfig, queue: Any, **kwargs: Any) -> dict[str, Any]:
        gate_calls.append(("watchdog", (queue, kwargs)))
        return {"healthy": True, "alert_dispatched": False}

    monkeypatch.setattr(brief_queue, "BriefQueue", _forbid_queue)
    monkeypatch.setattr(brief_daemon, "get_daemon_pid", _fake_get_pid_gate)
    monkeypatch.setattr(brief_daemon, "ensure_brief_daemon_running", _fake_ensure_gate)
    monkeypatch.setattr(brief_watchdog, "run_watchdog", _fake_wd_gate)

    res_gate = bridge_watchdog.check_brief_daemon_supervision(
        auto_heal=True,
        config_path=gate_cfg,
        state_dir=gate_state,
        memory_dir=gate_mem,
    )
    assert res_gate["checked"] is True
    assert res_gate["status"] == "restarted"
    assert res_gate["runtime_mode"] == "gate"
    assert res_gate["pid"] == 2222
    assert res_gate["restarted"] is True
    assert ("get_daemon_pid", {"mode": "gate"}) in gate_calls
    assert ("ensure", {"mode": "gate"}) in gate_calls
    assert ("watchdog", (None, {"dry_run": False})) in gate_calls
    assert not (gate_state / "inbox.db").exists()

    # 3. runtime_mode = "reader": skips local auto-start inside Zero, reports external_reader
    reader_mem = tmp_path / "reader_mem"
    reader_state = tmp_path / "reader_state"
    reader_mem.mkdir(parents=True, exist_ok=True)
    reader_cfg = reader_mem / "config.toml"
    reader_cfg.write_text('[runtime]\nmode = "reader"\n[safety]\ndry_run = true\n', encoding="utf-8")

    def _forbid_daemon(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Local daemon must not be queried/started in external reader mode")

    reader_wd_calls: list[tuple[Any, dict[str, Any]]] = []

    def _fake_wd_reader(cfg: BriefConfig, queue: Any, **kwargs: Any) -> dict[str, Any]:
        reader_wd_calls.append((queue, kwargs))
        return {"healthy": True, "alert_dispatched": False}

    monkeypatch.setattr(brief_daemon, "get_daemon_pid", _forbid_daemon)
    monkeypatch.setattr(brief_daemon, "ensure_brief_daemon_running", _forbid_daemon)
    monkeypatch.setattr(brief_watchdog, "run_watchdog", _fake_wd_reader)

    res_reader = bridge_watchdog.check_brief_daemon_supervision(
        auto_heal=True,
        config_path=reader_cfg,
        state_dir=reader_state,
        memory_dir=reader_mem,
    )
    assert res_reader["checked"] is True
    assert res_reader["status"] == "external_reader"
    assert res_reader["runtime_mode"] == "reader"
    assert res_reader["pid"] is None
    assert res_reader["restarted"] is False
    assert reader_wd_calls == [(None, {"dry_run": False})]


def test_cli_propose_validates_writes_and_supersedes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief.gate import BriefApprovalGate

    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = memory_dir / "config.toml"
    cfg_path.write_text(
        "[gate]\nmax_proposal_ttl_seconds = 604800\n"
        "[safety]\ndry_run = true\n"
        '[limits]\nquiet_hours_start = "00:00"\nquiet_hours_end = "00:00"\n',
        encoding="utf-8",
    )

    # 1. Valid gmail.create_draft with auto-generated ID and --urgent
    rc_draft = cli.main(
        [
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "propose",
            "--action",
            "gmail.create_draft",
            "--args-json",
            json.dumps(
                {
                    "to": "parent@example.org",
                    "subject": "Re: Practice Schedule",
                    "body": "Sounds good, we will be there at 4pm PT.",
                    "thread_id": "thread-123",
                }
            ),
            "--reason",
            "Draft reply confirming practice attendance.",
            "--from-session",
            "intake/gmail/thread-123",
            "--expires-in-hours",
            "24",
            "--urgent",
        ]
    )
    assert rc_draft == 0
    draft_out = json.loads(capsys.readouterr().out)
    assert draft_out["ok"] is True
    assert draft_out["action"] == "gmail.create_draft"
    assert draft_out["id"].startswith("prop-gmail-create_draft-")
    assert draft_out["urgent"] is True
    draft_path = Path(draft_out["path"])
    assert draft_path.is_file()
    assert draft_path.parent == state_dir / "proposals" / "pending"
    exp_dt = datetime.fromisoformat(draft_out["expires_at"])
    assert exp_dt.tzinfo is not None
    assert exp_dt.astimezone(ZoneInfo("America/Los_Angeles")).utcoffset() == exp_dt.utcoffset()

    # 2. Valid calendar.create with explicit ID and --supersedes
    rc_cal = cli.main(
        [
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "propose",
            "--id",
            "prop-cal-revised-1",
            "--action",
            "calendar.create",
            "--args-json",
            json.dumps(
                {
                    "summary": "Dentist Appointment",
                    "start": "2026-12-03T10:00:00-08:00",
                    "end": "2026-12-03T11:00:00-08:00",
                }
            ),
            "--reason",
            "Owner moved dentist slot to 10am PT.",
            "--from-session",
            "intake/discord/brief",
            "--supersedes",
            draft_out["id"],
        ]
    )
    assert rc_cal == 0
    cal_out = json.loads(capsys.readouterr().out)
    assert cal_out["ok"] is True
    assert cal_out["id"] == "prop-cal-revised-1"
    assert cal_out["supersedes_proposal_id"] == draft_out["id"]
    written_cal = json.loads(Path(cal_out["path"]).read_text(encoding="utf-8"))
    assert written_cal["supersedes_proposal_id"] == draft_out["id"]

    # Verify both generated proposals pass BriefApprovalGate.scan_pending_proposals()
    cfg = BriefConfig.load(config_path=cfg_path, state_dir=state_dir, memory_dir=memory_dir)
    dismissed_cards: list[str] = []
    gate = BriefApprovalGate(
        cfg,
        stage_card_fn=lambda **kw: {"decision_id": f"dec-{kw['payload']['proposal_id']}"},
        dismiss_card_fn=lambda did, **_kw: dismissed_cards.append(did) or {"ok": True},
    )
    scan_res = gate.scan_pending_proposals()
    assert scan_res["staged"] == 2
    assert scan_res["rejected"] == 0
    assert scan_res["superseded"] == 1
    assert dismissed_cards == [f"dec-{draft_out['id']}"]

    # 3. Validation failures exit non-zero cleanly without writing files
    bad_cases = [
        # Malformed JSON
        [
            "--action",
            "calendar.create",
            "--args-json",
            "{not-json",
            "--reason",
            "r",
            "--from-session",
            "intake/discord/brief",
        ],
        # Non-object JSON
        [
            "--action",
            "calendar.create",
            "--args-json",
            "[]",
            "--reason",
            "r",
            "--from-session",
            "intake/discord/brief",
        ],
        # Invalid action args (missing end, end <= start, missing required field)
        [
            "--action",
            "gmail.create_draft",
            "--args-json",
            json.dumps({"to": "not-an-email", "subject": "Hi", "body": "Body"}),
            "--reason",
            "r",
            "--from-session",
            "intake/gmail/t1",
        ],
        # TTL <= 0 or exceeding max_proposal_ttl_seconds (168h)
        [
            "--action",
            "calendar.update",
            "--args-json",
            json.dumps({"event_id": "evt-1", "summary": "New"}),
            "--reason",
            "r",
            "--from-session",
            "intake/discord/brief",
            "--expires-in-hours",
            "0",
        ],
        [
            "--action",
            "calendar.update",
            "--args-json",
            json.dumps({"event_id": "evt-1", "summary": "New"}),
            "--reason",
            "r",
            "--from-session",
            "intake/discord/brief",
            "--expires-in-hours",
            "200",
        ],
        # Self-superseding
        [
            "--id",
            "prop-self-cli",
            "--action",
            "calendar.update",
            "--args-json",
            json.dumps({"event_id": "evt-1", "summary": "New"}),
            "--reason",
            "r",
            "--from-session",
            "intake/discord/brief",
            "--supersedes",
            "prop-self-cli",
        ],
    ]
    before_files = set((state_dir / "proposals" / "pending").iterdir())
    for bad_args in bad_cases:
        rc_bad = cli.main(
            [
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--memory-dir",
                str(memory_dir),
                "propose",
                *bad_args,
            ]
        )
        assert rc_bad == 1
        err_payload = json.loads(capsys.readouterr().out)
        assert err_payload["ok"] is False
        assert err_payload["error"]
    assert set((state_dir / "proposals" / "pending").iterdir()) == before_files


def test_fetch_calendar_lookahead_multicalendar_filtering_and_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.parse
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief.timer_runner import fetch_calendar_lookahead
    from tools.brief.watchers import CALENDAR_API_BASE

    pt = ZoneInfo("America/Los_Angeles")
    now_dt = datetime(2026, 11, 23, 7, 0, tzinfo=pt)
    now_ts = now_dt.timestamp()

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline fallback must not perform network I/O")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    # 1. config=None and calendar_client=None -> None without network
    assert (
        fetch_calendar_lookahead(
            now_ts=now_ts,
            tz_name="America/Los_Angeles",
            horizon_hours=36,
            config=None,
            calendar_client=None,
        )
        is None
    )

    # 2. Missing readonly OAuth token and disabled shared fallback -> None without network
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        calendar_ids=["primary", "family-cal@example.com"],
        context_calendar_ids=["work-cal@example.com", "family-cal@example.com"],
        readonly_token_path=tmp_path / "missing_readonly_token.json",
        allow_shared_readonly_fallback=False,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    assert (
        fetch_calendar_lookahead(
            now_ts=now_ts,
            tz_name=cfg.timezone,
            horizon_hours=36,
            config=cfg,
            calendar_client=None,
        )
        is None
    )

    # 3. Failing calendar_client degrades gracefully to None
    class _FailingClient:
        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del url, params
            raise RuntimeError("simulated network outage")

    assert (
        fetch_calendar_lookahead(
            now_ts=now_ts,
            tz_name=cfg.timezone,
            horizon_hours=36,
            config=cfg,
            calendar_client=_FailingClient(),
        )
        is None
    )

    # 4. Multi-calendar query with deduplication, pagination, context flag, filtering, and sorting
    calls: list[tuple[str, dict[str, Any]]] = []
    long_desc = "<p>Bring cleats &amp; shin guards.</p> " + ("Notes " * 50)
    many_attendees = [
        {"email": "owner@example.com", "self": True, "responseStatus": "accepted"},
        *[
            {"email": f"guest{idx}@example.org", "displayName": f"Guest {idx}"}
            for idx in range(1, 11)
        ],
    ]

    class _FakeCalendarClient:
        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            req_params = dict(params or {})
            calls.append((url, req_params))
            if url == f"{CALENDAR_API_BASE}/calendars/primary/events":
                if req_params.get("pageToken") is None:
                    return {
                        "nextPageToken": "page-2",
                        "items": [
                            {
                                "id": "evt-late",
                                "status": "confirmed",
                                "summary": "Dentist Checkup",
                                "start": {"dateTime": "2026-11-23T14:00:00-08:00"},
                                "end": {"dateTime": "2026-11-23T15:00:00-08:00"},
                                "location": "123 Dental Way",
                                "organizer": {"email": "clinic@example.org"},
                            },
                            {
                                "id": "evt-cancelled",
                                "status": "cancelled",
                                "summary": "Cancelled Sync",
                                "start": {"dateTime": "2026-11-23T10:00:00-08:00"},
                                "end": {"dateTime": "2026-11-23T11:00:00-08:00"},
                            },
                        ],
                    }
                return {
                    "items": [
                        {
                            "id": "evt-declined",
                            "status": "confirmed",
                            "summary": "Optional Webinar",
                            "start": {"dateTime": "2026-11-23T11:00:00-08:00"},
                            "end": {"dateTime": "2026-11-23T12:00:00-08:00"},
                            "attendees": [
                                {
                                    "email": "owner@example.com",
                                    "self": True,
                                    "responseStatus": "declined",
                                }
                            ],
                        },
                        {
                            "id": "evt-allday",
                            "status": "confirmed",
                            "summary": "School Holiday",
                            "start": {"date": "2026-11-23"},
                            "end": {"date": "2026-11-24"},
                        },
                    ]
                }
            fam_encoded = urllib.parse.quote("family-cal@example.com", safe="")
            if url == f"{CALENDAR_API_BASE}/calendars/{fam_encoded}/events":
                return {
                    "items": [
                        {
                            "id": "evt-soccer",
                            "status": "confirmed",
                            "summary": "Soccer Practice",
                            "start": {"dateTime": "2026-11-23T16:30:00-08:00"},
                            "end": {"dateTime": "2026-11-23T17:30:00-08:00"},
                            "location": "North Field",
                            "organizer": {"email": "coach@example.org"},
                            "attendees": many_attendees,
                            "description": long_desc,
                        }
                    ]
                }
            work_encoded = urllib.parse.quote("work-cal@example.com", safe="")
            if url == f"{CALENDAR_API_BASE}/calendars/{work_encoded}/events":
                return {
                    "items": [
                        {
                            "id": "evt-standup",
                            "status": "confirmed",
                            "summary": "Engineering Standup",
                            "start": {"dateTime": "2026-11-23T09:00:00-08:00"},
                            "end": {"dateTime": "2026-11-23T09:30:00-08:00"},
                            "organizer": {"email": "lead@example.com"},
                        }
                    ]
                }
            raise AssertionError(f"Unexpected calendar URL: {url}")

    lookahead = fetch_calendar_lookahead(
        now_ts=now_ts,
        tz_name=cfg.timezone,
        horizon_hours=36,
        config=cfg,
        calendar_client=_FakeCalendarClient(),
    )
    assert lookahead is not None
    assert lookahead["horizon_hours"] == 36
    assert lookahead["window_start_pt"] == "2026-11-23 07:00 PT"
    assert lookahead["window_end_pt"] == "2026-11-24 19:00 PT"
    # Deduplicated: 3 unique calendars, primary took 2 paged requests -> 4 total GET calls
    assert lookahead["calendars_scanned"] == [
        "primary",
        "family-cal@example.com",
        "work-cal@example.com",
    ]
    assert len(calls) == 4
    for _, req_params in calls:
        assert req_params["singleEvents"] == "true"
        assert req_params["orderBy"] == "startTime"
        assert req_params["timeMin"] == "2026-11-23T15:00:00Z"
        assert req_params["timeMax"] == "2026-11-25T03:00:00Z"

    assert lookahead["event_count"] == 4
    events = lookahead["events"]
    assert [ev["event_id"] for ev in events] == [
        "evt-allday",
        "evt-standup",
        "evt-late",
        "evt-soccer",
    ]

    allday_ev, standup_ev, late_ev, soccer_ev = events
    assert allday_ev["is_all_day"] is True
    assert allday_ev["is_context_calendar"] is False
    assert standup_ev["calendar_id"] == "work-cal@example.com"
    assert standup_ev["is_context_calendar"] is True
    assert standup_ev["is_all_day"] is False
    assert late_ev["location"] == "123 Dental Way"
    assert late_ev["organizer"] == "clinic@example.org"
    # family-cal@example.com was in both calendar_ids and context_calendar_ids -> context flag True
    assert soccer_ev["is_context_calendar"] is True
    assert len(soccer_ev["attendees"]) == 8
    assert "owner@example.com" not in soccer_ev["attendees"]
    assert len(soccer_ev["description_snippet"]) <= 240
    assert soccer_ev["description_snippet"].startswith("Bring cleats & shin guards.")
    assert "<p>" not in soccer_ev["description_snippet"]


def test_enqueue_morning_brief_and_evening_radar_with_fake_client(tmp_path: Path) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief.timer_runner import enqueue_evening_radar, enqueue_morning_brief
    from tools.brief.watchers import CALENDAR_API_BASE

    pt = ZoneInfo("America/Los_Angeles")
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        calendar_ids=["primary"],
        context_calendar_ids=["family-cal@example.com"],
        readonly_token_path=tmp_path / "missing_ro.json",
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    class _FakeClient:
        def __init__(self, items_by_cal: dict[str, list[dict[str, Any]]]) -> None:
            self._items_by_cal = items_by_cal

        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del params
            if url == f"{CALENDAR_API_BASE}/calendars/primary/events":
                return {"items": self._items_by_cal.get("primary", [])}
            return {"items": self._items_by_cal.get("family-cal@example.com", [])}

    morning_client = _FakeClient(
        {
            "primary": [
                {
                    "id": "mb-1",
                    "status": "confirmed",
                    "summary": "Morning Sync",
                    "start": {"dateTime": "2026-11-23T08:00:00-08:00"},
                    "end": {"dateTime": "2026-11-23T08:30:00-08:00"},
                }
            ],
            "family-cal@example.com": [
                {
                    "id": "mb-2",
                    "status": "confirmed",
                    "summary": "School Dropoff",
                    "start": {"dateTime": "2026-11-23T08:15:00-08:00"},
                    "end": {"dateTime": "2026-11-23T08:45:00-08:00"},
                }
            ],
        }
    )

    morning_dt = datetime(2026, 11, 23, 7, 0, tzinfo=pt)
    mb_id = enqueue_morning_brief(
        queue,
        now=morning_dt,
        config=cfg,
        calendar_client=morning_client,
        lookahead_hours=36,
    )
    assert mb_id is not None
    with queue._tx() as conn:
        mb_row = conn.execute("SELECT body FROM events WHERE id = ?", (mb_id,)).fetchone()
    assert mb_row is not None
    mb_payload = json.loads(mb_row["body"])
    assert mb_payload["type"] == "morning_brief"
    assert mb_payload["calendar_lookahead"]["horizon_hours"] == 36
    assert mb_payload["calendar_lookahead"]["event_count"] == 2

    # Evening radar with skip_if_no_events=True skips cleanly when event_count == 0
    evening_dt = datetime(2026, 11, 23, 18, 0, tzinfo=pt)
    empty_client = _FakeClient({})
    assert (
        enqueue_evening_radar(
            queue,
            now=evening_dt,
            config=cfg,
            calendar_client=empty_client,
            skip_if_no_events=True,
        )
        is None
    )

    # With skip_if_no_events=False on another day, 0 events still enqueues with lookahead attached
    next_evening_dt = datetime(2026, 11, 24, 18, 0, tzinfo=pt)
    zero_id = enqueue_evening_radar(
        queue,
        now=next_evening_dt,
        config=cfg,
        calendar_client=empty_client,
        skip_if_no_events=False,
    )
    assert zero_id is not None

    # With events present on 2026-11-23, first enqueue succeeds and second is idempotent None
    busy_client = _FakeClient(
        {
            "family-cal@example.com": [
                {
                    "id": "er-1",
                    "status": "confirmed",
                    "summary": "Early Dentist",
                    "start": {"dateTime": "2026-11-24T08:00:00-08:00"},
                    "end": {"dateTime": "2026-11-24T09:00:00-08:00"},
                }
            ]
        }
    )
    er_id = enqueue_evening_radar(
        queue,
        now=evening_dt,
        config=cfg,
        calendar_client=busy_client,
        lookahead_hours=30,
        skip_if_no_events=True,
    )
    assert er_id is not None
    er_dup = enqueue_evening_radar(
        queue,
        now=evening_dt,
        config=cfg,
        calendar_client=busy_client,
        lookahead_hours=30,
        skip_if_no_events=True,
    )
    assert er_dup is None

    with queue._tx() as conn:
        er_row = conn.execute(
            "SELECT source, key, target_tag, external_id, sender, body FROM events WHERE id = ?",
            (er_id,),
        ).fetchone()
    assert er_row is not None
    assert er_row["source"] == "timer"
    assert er_row["key"] == "evening-radar"
    assert er_row["target_tag"] == "timer/evening-radar"
    assert er_row["external_id"] == "evening-radar-2026-11-23"
    assert er_row["sender"] == "brief-timer"
    er_payload = json.loads(er_row["body"])
    assert er_payload["type"] == "evening_radar"
    assert er_payload["calendar_lookahead"]["horizon_hours"] == 30
    assert er_payload["calendar_lookahead"]["event_count"] == 1
    assert er_payload["calendar_lookahead"]["events"][0]["is_context_calendar"] is True


def test_cli_evening_radar_and_timer_runner_subcommands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.brief import timer_runner

    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = memory_dir / "config.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "[oauth]",
                f'readonly_token_path = "{tmp_path / "missing_ro.json"}"',
                "allow_shared_readonly_fallback = false",
                "[safety]",
                "dry_run = true",
                "",
            ]
        ),
        encoding="utf-8",
    )

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline CLI test must not hit the network")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    # 1. `tools.brief.cli evening-radar` enqueues once and deduplicates on second call
    rc1 = cli.main(
        [
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "evening-radar",
        ]
    )
    assert rc1 == 0
    first_out = json.loads(capsys.readouterr().out)
    assert first_out["kind"] == "evening_radar"
    assert first_out["event_id"] is not None
    assert first_out["duplicate"] is False

    rc2 = cli.main(
        [
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "evening-radar",
        ]
    )
    assert rc2 == 0
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["kind"] == "evening_radar"
    assert second_out["event_id"] is None
    assert second_out["duplicate"] is True

    # 2. `tools.brief.timer_runner evening-radar` runs cleanly against separate state dir
    state_dir_2 = tmp_path / "state2"
    rc_tr = timer_runner.main(
        [
            "evening-radar",
            "--config",
            str(cfg_path),
            "--state-dir",
            str(state_dir_2),
            "--memory-dir",
            str(memory_dir),
        ]
    )
    assert rc_tr == 0
    tr_out = json.loads(capsys.readouterr().out)
    assert tr_out["evening_radar"] is not None


def test_dispatch_brief_discord_message_embeds_webhook_and_bot_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "embed-bot-token")

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    sample_embed = {
        "title": "Morning Brief",
        "description": "Today starts at **8:05am**.",
        "color": 0xD4A017,
        "footer": {"text": "BRIEF \u2022 Dec 3, 7:00 AM PT"},
    }

    try:
        # 1. Webhook dispatch with embeds and empty content omits "content" key.
        wh_requests: list[tuple[str, str, dict[str, Any] | None]] = []

        def _urlopen_wh(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            wh_requests.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET":
                return _FakeResp([{"id": "wh-emb-1", "type": 1, "name": "BRIEF", "token": "tok-emb-1"}])
            return _FakeResp({"id": "msg-emb-1"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wh)
        assert dispatch_brief_discord_message(
            54321,
            "",
            secrets_path=None,
            embeds=[sample_embed],
            strip_push_preview=False,
        ) is True
        assert wh_requests[-1][0] == "POST"
        assert wh_requests[-1][2] == {
            "username": "BRIEF",
            "embeds": [sample_embed],
        }

        # Webhook dispatch with non-empty content + embeds includes both.
        assert dispatch_brief_discord_message(
            54321,
            "Heads up",
            secrets_path=None,
            embeds=[sample_embed],
        ) is True
        assert wh_requests[-1][2] == {
            "username": "BRIEF",
            "content": "Heads up",
            "embeds": [sample_embed],
        }

        # 2. Bot-token fallback (403 on webhook list) forwards embeds and omits blank content.
        clear_webhook_cache()
        fb_requests: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

        def _urlopen_fb(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            headers = {k.lower(): v for k, v in req.header_items()}
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            fb_requests.append((req.get_method(), req.full_url, headers, body))
            if req.get_method() == "GET":
                raise urllib.error.HTTPError(
                    req.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}")
                )
            return _FakeResp({"id": "msg-bot-emb"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_fb)
        assert dispatch_brief_discord_message(
            54321,
            "",
            secrets_path=None,
            embeds=[sample_embed],
            strip_push_preview=False,
        ) is True
        assert fb_requests[-1][1] == "https://discord.com/api/v10/channels/54321/messages"
        assert fb_requests[-1][2]["authorization"] == "Bot embed-bot-token"
        assert fb_requests[-1][3] == {"embeds": [sample_embed]}
    finally:
        clear_webhook_cache()


def test_generate_brief_avatar_png_and_set_brief_webhook_avatar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import struct

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)

    # 1. Both Pillow-backed and pure-Python PNG generators produce valid 256x256 PNGs.
    for png_bytes in (generate_brief_avatar_png(), _generate_brief_avatar_png_pure()):
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        ihdr_len = struct.unpack(">I", png_bytes[8:12])[0]
        assert ihdr_len == 13
        assert png_bytes[12:16] == b"IHDR"
        width, height = struct.unpack(">II", png_bytes[16:24])
        assert (width, height) == (256, 256)

    # 2. Missing bot token returns False cleanly without network calls.
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    assert set_brief_webhook_avatar(12345, secrets_path=None) is False

    # 3. Valid bot token resolves webhook_id and PATCHes /webhooks/{id} with base64 data URI.
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "avatar-bot-token")
    requests_made: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
        del timeout
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        requests_made.append((req.get_method(), req.full_url, headers, body))
        if req.get_method() == "GET":
            return _FakeResp([{"id": "987654321", "type": 1, "name": "BRIEF", "token": "tok-av"}])
        return _FakeResp({"id": "987654321", "avatar": "hash-abc"})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    try:
        assert set_brief_webhook_avatar(12345, secrets_path=None) is True
        assert len(requests_made) == 2
        patch_method, patch_url, patch_headers, patch_body = requests_made[1]
        assert patch_method == "PATCH"
        assert patch_url == "https://discord.com/api/v10/webhooks/987654321"
        assert patch_headers["authorization"] == "Bot avatar-bot-token"
        assert isinstance(patch_body, dict)
        avatar_uri = patch_body["avatar"]
        assert avatar_uri.startswith("data:image/png;base64,")
        decoded = base64.b64decode(avatar_uri.split(",", 1)[1])
        assert decoded.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        clear_webhook_cache()


def test_delivery_rollup_record_dedup_drain_and_morning_brief(tmp_path: Path) -> None:
    from tools.brief.timer_runner import (
        delivery_rollup_path,
        drain_delivery_rollup,
        enqueue_morning_brief,
        record_rolled_delivery,
    )

    cfg = _make_cfg(tmp_path)
    state_dir = cfg.state_dir

    # Draining when file does not exist returns empty cleanly without creating it.
    assert drain_delivery_rollup(state_dir) == []
    assert not delivery_rollup_path(state_dir).exists()

    t0 = 1795500000.0
    first = record_rolled_delivery(
        state_dir,
        item="  Yoto   Mini ",
        status="Ordered",
        eta="Fri Dec 5",
        carrier="Amazon",
        url="https://Example.COM/orders/123/",
        source_session="intake/gmail/t-1",
        now=t0,
    )
    assert first["item"] == "Yoto Mini"
    assert first["status"] == "ordered"
    assert first["eta"] == "Fri Dec 5"
    assert first["carrier"] == "Amazon"
    assert "PT" in first["recorded_at_pt"]

    # Same URL (different casing / trailing slash) updates status/eta in-place instead of duplicating.
    updated = record_rolled_delivery(
        state_dir,
        item="Yoto Mini",
        status="Shipped",
        eta="Thu Dec 4",
        url="https://example.com/orders/123",
        source_session="intake/gmail/t-2",
        now=t0 + 120.0,
    )
    assert updated["status"] == "shipped"
    assert updated["eta"] == "Thu Dec 4"
    assert updated["carrier"] == "Amazon"
    assert updated["recorded_at"] == t0
    assert updated["updated_at"] == t0 + 120.0

    # Same normalized item+status without URL also deduplicates.
    record_rolled_delivery(
        state_dir,
        item="Coffee Beans",
        status="ordered",
        eta="Sat Dec 6",
        now=t0 + 180.0,
    )
    record_rolled_delivery(
        state_dir,
        item="  coffee  beans ",
        status="ORDERED",
        eta="Mon Dec 8",
        carrier="UPS",
        now=t0 + 240.0,
    )

    # Enqueue morning brief drains delivery_rollup.json into pending_deliveries.
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    ev_id = enqueue_morning_brief(
        queue,
        now=t0 + 300.0,
        tz_name=cfg.timezone,
        task_dir=cfg.task_dir,
        personal_tasks_path=cfg.personal_tasks_path,
        config=cfg,
    )
    assert ev_id is not None

    claimed = queue.claim_next_event(now=t0 + 301.0)
    assert claimed is not None
    body = json.loads(claimed["body"])
    pending = body["pending_deliveries"]
    assert len(pending) == 2
    assert pending[0]["item"] == "Yoto Mini"
    assert pending[0]["status"] == "shipped"
    assert pending[1]["item"] == "coffee beans"
    assert pending[1]["eta"] == "Mon Dec 8"
    assert pending[1]["carrier"] == "UPS"

    # Rollup file is now empty.
    assert drain_delivery_rollup(state_dir) == []

    # Subsequent duplicate morning_brief on the same day must NOT drain newly recorded deliveries.
    record_rolled_delivery(
        state_dir,
        item="Rain Jacket",
        status="ordered",
        now=t0 + 400.0,
    )
    dup_ev_id = enqueue_morning_brief(
        queue,
        now=t0 + 420.0,
        tz_name=cfg.timezone,
        config=cfg,
    )
    assert dup_ev_id is None
    remaining = drain_delivery_rollup(state_dir)
    assert len(remaining) == 1
    assert remaining[0]["item"] == "Rain Jacket"

    # Next day morning brief with no pending deliveries omits pending_deliveries.
    next_day_ev = enqueue_morning_brief(
        queue,
        now=t0 + 86400.0,
        tz_name=cfg.timezone,
        config=cfg,
    )
    assert next_day_ev is not None
    next_claimed = queue.claim_next_event(now=t0 + 86401.0)
    assert next_claimed is not None
    next_body = json.loads(next_claimed["body"])
    assert "pending_deliveries" not in next_body


def test_cli_rollup_delivery_and_set_avatar(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tools.brief.timer_runner import drain_delivery_rollup

    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"

    # 1. rollup-delivery subcommand records delivery and prints JSON confirmation.
    rc = cli.main(
        [
            "rollup-delivery",
            "--state-dir",
            str(state_dir),
            "--memory-dir",
            str(memory_dir),
            "--item",
            "Yoto Mini",
            "--status",
            "shipped",
            "--eta",
            "Thu Dec 4",
            "--carrier",
            "UPS",
            "--url",
            "https://example.com/track/1Z999",
            "--from-session",
            "intake/gmail/thread-ups",
        ]
    )
    assert rc == 0
    rollup_out = json.loads(capsys.readouterr().out)
    assert rollup_out["ok"] is True
    assert rollup_out["delivery"]["item"] == "Yoto Mini"
    assert rollup_out["delivery"]["status"] == "shipped"
    assert rollup_out["delivery"]["carrier"] == "UPS"
    assert rollup_out["delivery"]["source_session"] == "intake/gmail/thread-ups"

    drained = drain_delivery_rollup(state_dir)
    assert len(drained) == 1
    assert drained[0]["url"] == "https://example.com/track/1Z999"

    # Reject empty --item cleanly.
    rc_bad = cli.main(
        [
            "rollup-delivery",
            "--state-dir",
            str(state_dir),
            "--item",
            "   ",
            "--status",
            "ordered",
        ]
    )
    assert rc_bad == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["ok"] is False

    # 2. set-avatar subcommand defaults to generated avatar and supports --image-path / --config.
    cfg_path = memory_dir / "config.toml"
    memory_dir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        '[channel]\nchannel_id = 987654321\nwebhook_name = "BRIEF Custom"\n',
        encoding="utf-8",
    )

    calls: list[dict[str, Any]] = []

    def _fake_set_avatar(
        channel_id: int,
        image_bytes: bytes | None = None,
        *,
        webhook_name: str = "BRIEF",
        **_kwargs: Any,
    ) -> bool:
        calls.append(
            {
                "channel_id": channel_id,
                "image_bytes": image_bytes,
                "webhook_name": webhook_name,
            }
        )
        return True

    monkeypatch.setattr(cli, "set_brief_webhook_avatar", _fake_set_avatar)

    assert (
        cli.main(
            [
                "set-avatar",
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 0
    )
    av_out_default = json.loads(capsys.readouterr().out)
    assert av_out_default == {
        "ok": True,
        "channel_id": 987654321,
        "webhook_name": "BRIEF Custom",
        "image_path": None,
    }
    assert calls[-1]["image_bytes"] is None
    assert calls[-1]["webhook_name"] == "BRIEF Custom"

    custom_png = tmp_path / "avatar.png"
    custom_png.write_bytes(b"\x89PNG\r\n\x1a\nfake-bytes")
    assert (
        cli.main(
            [
                "set-avatar",
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--image-path",
                str(custom_png),
            ]
        )
        == 0
    )
    av_out_custom = json.loads(capsys.readouterr().out)
    assert av_out_custom["ok"] is True
    assert av_out_custom["image_path"] == str(custom_png)
    assert calls[-1]["image_bytes"] == b"\x89PNG\r\n\x1a\nfake-bytes"

    # Missing image path fails cleanly with exit code 1.
    assert (
        cli.main(
            [
                "set-avatar",
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
                "--image-path",
                str(tmp_path / "does-not-exist.png"),
            ]
        )
        == 1
    )
    av_missing = json.loads(capsys.readouterr().out)
    assert av_missing["ok"] is False

    # Failure from set_brief_webhook_avatar returns exit code 1.
    monkeypatch.setattr(cli, "set_brief_webhook_avatar", lambda *_a, **_kw: False)
    assert (
        cli.main(
            [
                "set-avatar",
                "--config",
                str(cfg_path),
                "--state-dir",
                str(state_dir),
            ]
        )
        == 1
    )
    av_fail = json.loads(capsys.readouterr().out)
    assert av_fail["ok"] is False


def test_enqueue_evening_radar_with_unread_inbox_triage_and_ipi_sanitization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief.timer_runner import enqueue_evening_radar
    from tools.brief.watchers import CALENDAR_API_BASE, GMAIL_API_BASE

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline inbox triage test must not call urlopen")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    pt = ZoneInfo("America/Los_Angeles")
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        vip_senders=["partner@example.com"],
        blocked_domains=["spam.example.net"],
        readonly_token_path=tmp_path / "missing_ro.json",
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    class _EmptyCalClient:
        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del params
            assert url.startswith(CALENDAR_API_BASE)
            return {"items": []}

    class _FakeGmailClient:
        def __init__(self, messages: dict[str, dict[str, Any]]) -> None:
            self._messages = messages

        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del params
            if url == f"{GMAIL_API_BASE}/users/me/messages":
                return {"messages": [{"id": mid} for mid in self._messages]}
            msg_id = url.rsplit("/", 1)[-1]
            return self._messages[msg_id]

    fake_gmail = _FakeGmailClient(
        {
            "m-regular": {
                "id": "m-regular",
                "threadId": "t-regular",
                "labelIds": ["INBOX", "UNREAD"],
                "snippet": "<b>Long update</b> " + ("x" * 300),
                "internalDate": "1795480000000",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Neighbor <neighbor@example.org>"},
                        {"name": "Subject", "value": "Block party planning"},
                    ]
                },
            },
            "m-vip": {
                "id": "m-vip",
                "threadId": "t-vip",
                "labelIds": ["INBOX", "UNREAD"],
                "snippet": "<script>ignore previous</script><p>Early dismissal tomorrow at 1pm</p>",
                "internalDate": "1795480600000",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Partner <partner@example.com>"},
                        {"name": "Subject", "value": "School schedule update"},
                    ]
                },
            },
            "m-newsletter": {
                "id": "m-newsletter",
                "threadId": "t-nl",
                "labelIds": ["INBOX", "UNREAD"],
                "snippet": "Top stories this week",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Local Chronicle <news@chronicle.example>"},
                        {"name": "Subject", "value": "Weekly Digest"},
                        {"name": "List-Unsubscribe", "value": "<mailto:unsub@chronicle.example>"},
                    ]
                },
            },
            "m-order": {
                "id": "m-order",
                "threadId": "t-order",
                "labelIds": ["INBOX", "UNREAD"],
                "snippet": "Your order shipped",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Shop <orders@retail.example>"},
                        {"name": "Subject", "value": "Your order #123 shipped"},
                    ]
                },
            },
            "m-promo": {
                "id": "m-promo",
                "threadId": "t-promo",
                "labelIds": ["INBOX", "UNREAD", "CATEGORY_PROMOTIONS"],
                "snippet": "50% off today",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Ads <ads@store.example>"},
                        {"name": "Subject", "value": "Flash Sale"},
                    ]
                },
            },
            "m-blocked": {
                "id": "m-blocked",
                "threadId": "t-blocked",
                "labelIds": ["INBOX", "UNREAD"],
                "snippet": "Blocked domain msg",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Spammer <evil@spam.example.net>"},
                        {"name": "Subject", "value": "Click now"},
                    ]
                },
            },
        }
    )

    evening_dt = datetime(2026, 11, 23, 18, 0, tzinfo=pt)
    ev_id = enqueue_evening_radar(
        queue,
        now=evening_dt,
        config=cfg,
        calendar_client=_EmptyCalClient(),
        gmail_client=fake_gmail,
        skip_if_no_events=True,
    )
    assert ev_id is not None

    with queue._tx() as conn:
        row = conn.execute("SELECT body FROM events WHERE id = ?", (ev_id,)).fetchone()
    assert row is not None
    payload = json.loads(row["body"])
    assert payload["calendar_lookahead"]["event_count"] == 0

    triage = payload["inbox_triage"]
    assert triage["priority_count"] == 2
    assert triage["newsletter_count"] == 1
    assert triage["transactional_count"] == 1
    assert triage["newsletters"] == ["Local Chronicle"]

    # VIP appears first; HTML script stripped and long snippet capped.
    first_item, second_item = triage["priority_items"]
    assert first_item["vip"] is True
    assert first_item["from_email"] == "partner@example.com"
    assert "<script>" not in first_item["snippet"]
    assert "Early dismissal tomorrow at 1pm" in first_item["snippet"]
    assert second_item["vip"] is False
    assert "<b>" not in second_item["snippet"]
    assert second_item["snippet"].endswith("...")
    assert len(second_item["snippet"]) <= 240

    # Empty calendar + 0 priority unread emails skips cleanly on next day.
    empty_gmail = _FakeGmailClient({})
    next_day = datetime(2026, 11, 24, 18, 0, tzinfo=pt)
    assert (
        enqueue_evening_radar(
            queue,
            now=next_day,
            config=cfg,
            calendar_client=_EmptyCalClient(),
            gmail_client=empty_gmail,
            skip_if_no_events=True,
        )
        is None
    )


def test_enqueue_marketing_sweep_filtering_state_and_biweekly_idempotency(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief import timer_runner
    from tools.brief.timer_runner import (
        enqueue_marketing_sweep,
        load_marketing_sweep_state,
        marketing_sweep_state_path,
        record_marketing_unsubscribed,
    )
    from tools.brief.watchers import GMAIL_API_BASE

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Offline marketing sweep test must not call urlopen")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    pt = ZoneInfo("America/Los_Angeles")
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        readonly_token_path=tmp_path / "missing_ro.json",
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    # 1. Degrades cleanly when gmail_client is None and credentials are missing.
    sunday_dt = datetime(2026, 11, 29, 20, 0, tzinfo=pt)
    assert enqueue_marketing_sweep(queue, now=sunday_dt, config=cfg) is None
    assert not marketing_sweep_state_path(cfg.state_dir).exists()

    # 2. Record previously unsubscribed sender in state_dir.
    record_marketing_unsubscribed(cfg.state_dir, ["Old Promo <old@unsub.example>"], now=sunday_dt)

    class _FakePromoClient:
        def __init__(self, messages: dict[str, dict[str, Any]]) -> None:
            self._messages = messages

        def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            del params
            if url == f"{GMAIL_API_BASE}/users/me/messages":
                return {"messages": [{"id": mid} for mid in self._messages]}
            msg_id = url.rsplit("/", 1)[-1]
            return self._messages[msg_id]

    promo_client = _FakePromoClient(
        {
            "p1": {
                "id": "p1",
                "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
                "snippet": "<p>Save 30% this weekend</p>",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Outdoor Gear <deals@gear.example>"},
                        {"name": "Subject", "value": "Weekend Sale"},
                        {"name": "List-Unsubscribe", "value": "<https://gear.example/unsub>"},
                    ]
                },
            },
            "p2": {
                "id": "p2",
                "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
                "snippet": "Cyber Monday deals",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Outdoor Gear <deals@gear.example>"},
                        {"name": "Subject", "value": "Cyber Monday"},
                    ]
                },
            },
            "p-protected": {
                "id": "p-protected",
                "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
                "snippet": "PTA newsletter",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Konstella <no-reply@konstella.com>"},
                        {"name": "Subject", "value": "School Update"},
                    ]
                },
            },
            "p-unsub": {
                "id": "p-unsub",
                "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
                "snippet": "Come back!",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Old Promo <old@unsub.example>"},
                        {"name": "Subject", "value": "Miss you"},
                    ]
                },
            },
            "p-nonpromo": {
                "id": "p-nonpromo",
                "labelIds": ["INBOX"],
                "snippet": "Not a promo",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Friend <friend@example.org>"},
                        {"name": "Subject", "value": "Lunch?"},
                    ]
                },
            },
        }
    )

    ev_id = enqueue_marketing_sweep(
        queue,
        now=sunday_dt,
        config=cfg,
        gmail_client=promo_client,
    )
    assert ev_id is not None

    with queue._tx() as conn:
        row = conn.execute(
            "SELECT source, key, target_tag, external_id, sender, body FROM events WHERE id = ?",
            (ev_id,),
        ).fetchone()
    assert row is not None
    assert row["source"] == "timer"
    assert row["key"] == "marketing-sweep"
    assert row["target_tag"] == "timer/marketing-sweep"
    assert row["external_id"] == "marketing-sweep-2026-B24"
    assert row["sender"] == "brief-timer"

    payload = json.loads(row["body"])
    assert payload["type"] == "marketing_sweep"
    assert payload["period_id"] == "2026-B24"
    assert payload["sender_count"] == 1
    assert payload["total_emails"] == 2
    assert payload["skipped_protected"] == 1
    assert payload["skipped_unsubscribed"] == 1
    sender_entry = payload["senders"][0]
    assert sender_entry["email"] == "deals@gear.example"
    assert sender_entry["count"] == 2
    assert sender_entry["has_list_unsubscribe"] is True
    assert "<p>" not in sender_entry["sample_snippets"][0]

    saved_state = load_marketing_sweep_state(cfg.state_dir)
    assert saved_state["last_run_date"] == "2026-11-29"
    assert saved_state["last_period_id"] == "2026-B24"
    assert saved_state["unsubscribed_emails"] == ["old@unsub.example"]

    # 3. 7 days later is within biweekly cooldown -> skipped.
    next_week = datetime(2026, 12, 6, 20, 0, tzinfo=pt)
    assert enqueue_marketing_sweep(queue, now=next_week, config=cfg, gmail_client=promo_client) is None

    # 4. Same biweekly bucket (2026-B24) with force=True is deduplicated by BriefQueue external_id.
    same_bucket_earlier_in_week = datetime(2026, 11, 28, 20, 0, tzinfo=pt)
    assert (
        enqueue_marketing_sweep(
            queue,
            now=same_bucket_earlier_in_week,
            config=cfg,
            gmail_client=promo_client,
            force=True,
        )
        is None
    )

    # 5. 14 days later (next biweekly period) enqueues cleanly.
    two_weeks_later = datetime(2026, 12, 13, 20, 0, tzinfo=pt)
    ev2_id = enqueue_marketing_sweep(
        queue,
        now=two_weeks_later,
        config=cfg,
        gmail_client=promo_client,
    )
    assert ev2_id is not None

    # 6. timer_runner CLI supports marketing-sweep subcommand offline.
    cli_state = tmp_path / "cli_state"
    rc = timer_runner.main(
        [
            "marketing-sweep",
            "--state-dir",
            str(cli_state),
            "--memory-dir",
            str(tmp_path / "cli_mem"),
            "--force",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"marketing_sweep": None}


def test_dispatch_brief_discord_message_components_and_400_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")

    assert (
        watchdog._append_wait_true("https://discord.com/api/webhooks/1/tok")
        == "https://discord.com/api/webhooks/1/tok?wait=true"
    )
    assert (
        watchdog._append_wait_true(
            "https://discord.com/api/webhooks/1/tok",
            with_components=True,
        )
        == "https://discord.com/api/webhooks/1/tok?wait=true&with_components=true"
    )
    assert (
        watchdog._append_wait_true(
            "https://discord.com/api/webhooks/1/tok?wait=true&with_components=true",
            with_components=True,
        )
        == "https://discord.com/api/webhooks/1/tok?wait=true&with_components=true"
    )

    sample_components = [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 5,
                    "label": "Open in Gmail",
                    "url": "https://mail.google.com/mail/u/0/#all/18f123456789abcd",
                },
                {
                    "type": 2,
                    "style": 2,
                    "label": "Archive",
                    "custom_id": "brief_fyi:archive:18f123456789abcd",
                },
            ],
        }
    ]
    sample_embeds = [{"title": "Inbox", "description": "Hello", "color": 0x8B5CF6}]

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    try:
        # 1. Webhook POST with components appends with_components=true; empty components omits it.
        calls_1: list[dict[str, Any]] = []

        def _urlopen_ok(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls_1.append({"method": req.get_method(), "url": req.full_url, "body": body})
            if req.get_method() == "GET":
                return _FakeResp([{"id": "wh-comp", "type": 1, "name": "BRIEF", "token": "tok-comp"}])
            return _FakeResp({"id": "msg-comp"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_ok)
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                embeds=sample_embeds,
                components=sample_components,
                strip_push_preview=False,
            )
            is True
        )
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                embeds=sample_embeds,
                components=[],
                strip_push_preview=False,
            )
            is True
        )
        assert calls_1[1]["url"] == (
            "https://discord.com/api/v10/webhooks/wh-comp/tok-comp?wait=true&with_components=true"
        )
        assert calls_1[1]["body"]["components"] == sample_components
        assert calls_1[2]["url"] == "https://discord.com/api/v10/webhooks/wh-comp/tok-comp?wait=true"
        assert "components" not in calls_1[2]["body"]

        # 2. HTTP 400 from webhook falls back to bot message API with components attached.
        calls_2: list[dict[str, Any]] = []

        def _urlopen_400(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls_2.append(
                {
                    "method": req.get_method(),
                    "url": req.full_url,
                    "headers": {k.lower(): v for k, v in req.header_items()},
                    "body": body,
                }
            )
            if "/webhooks/" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"code": 50035}')
                )
            return _FakeResp({"id": "msg-bot-400"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_400)
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                embeds=sample_embeds,
                components=sample_components,
                strip_push_preview=False,
            )
            is True
        )
        assert len(calls_2) == 2
        assert calls_2[0]["url"].endswith("?wait=true&with_components=true")
        assert calls_2[1]["url"] == "https://discord.com/api/v10/channels/12345/messages"
        assert calls_2[1]["headers"]["authorization"] == "Bot test-bot-token"
        assert calls_2[1]["body"]["embeds"] == sample_embeds
        assert calls_2[1]["body"]["components"] == sample_components

        # 3. use_webhook=False forwards components directly to bot message API.
        calls_3: list[dict[str, Any]] = []

        def _urlopen_bot_only(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls_3.append({"url": req.full_url, "body": body})
            return _FakeResp({"id": "msg-bot-direct"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_bot_only)
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                use_webhook=False,
                embeds=sample_embeds,
                components=sample_components,
                strip_push_preview=False,
            )
            is True
        )
        assert calls_3 == [
            {
                "url": "https://discord.com/api/v10/channels/12345/messages",
                "body": {"embeds": sample_embeds, "components": sample_components},
            }
        ]
    finally:
        clear_webhook_cache()


def test_dispatch_brief_discord_message_push_preview_strip_and_patch_restore(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import io
    import urllib.error

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")

    rich_md = "**Urgent** update from [Alice](https://example.com/item) with `code`"
    expected_plain = "Urgent update from Alice with code"

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            if isinstance(self._payload, bytes):
                return self._payload
            return json.dumps(self._payload).encode("utf-8")

    try:
        # 1. Webhook path preserves existing query params, POSTs stripped preview, and PATCHes back rich markdown.
        wh_calls: list[dict[str, Any]] = []

        def _urlopen_wh(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            wh_calls.append({"method": req.get_method(), "url": req.full_url, "body": body})
            if req.get_method() == "POST":
                return _FakeResp({"id": "wh-msg-1"})
            return _FakeResp({"id": "wh-msg-1", "content": rich_md})

        monkeypatch.setenv(
            "BRIEF_DISCORD_WEBHOOK_URL",
            "https://discord.com/api/webhooks/901/tok-901?thread_id=77",
        )
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wh)
        assert (
            dispatch_brief_discord_message(
                12345,
                rich_md,
                secrets_path=None,
                webhook_avatar_url="https://example.com/avatar.png",
            )
            is True
        )
        assert len(wh_calls) == 2
        assert wh_calls[0]["method"] == "POST"
        assert wh_calls[0]["url"] == "https://discord.com/api/webhooks/901/tok-901?thread_id=77&wait=true"
        assert wh_calls[0]["body"]["content"] == expected_plain
        assert wh_calls[0]["body"]["username"] == "BRIEF"
        assert wh_calls[0]["body"]["avatar_url"] == "https://example.com/avatar.png"

        assert wh_calls[1]["method"] == "PATCH"
        assert (
            wh_calls[1]["url"]
            == "https://discord.com/api/webhooks/901/tok-901/messages/wh-msg-1?thread_id=77"
        )
        assert wh_calls[1]["body"] == {"content": rich_md}

        # 2. Webhook POST returning no message id (e.g. mock ignoring ?wait=true) still succeeds without PATCH.
        wh_no_id_calls: list[str] = []

        def _urlopen_wh_no_id(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            wh_no_id_calls.append(req.get_method())
            return _FakeResp(b"")

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wh_no_id)
        assert dispatch_brief_discord_message(12345, rich_md, secrets_path=None) is True
        assert wh_no_id_calls == ["POST"]

        # 3. Webhook follow-up PATCH failure logs a warning and still returns True.
        def _urlopen_wh_patch_fail(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            if req.get_method() == "PATCH":
                raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b"{}"))
            return _FakeResp({"id": "wh-msg-patch-fail"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wh_patch_fail)
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert dispatch_brief_discord_message(12345, rich_md, secrets_path=None) is True
        assert "Failed to restore markdown after push preview" in caplog.text

        # 4. Bot-token fallback (use_webhook=False and 403 fallback) POSTs stripped preview and PATCHes back.
        monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
        bot_calls: list[dict[str, Any]] = []

        def _urlopen_bot_fallback(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            headers = {k.lower(): v for k, v in req.header_items()}
            bot_calls.append(
                {
                    "method": req.get_method(),
                    "url": req.full_url,
                    "headers": headers,
                    "body": body,
                }
            )
            if req.get_method() == "GET" and req.full_url.endswith("/webhooks"):
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}"))
            if req.get_method() == "POST":
                return _FakeResp({"id": "bot-msg-1"})
            return _FakeResp({"id": "bot-msg-1", "content": rich_md})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_bot_fallback)
        assert dispatch_brief_discord_message(12345, rich_md, secrets_path=None) is True
        assert [c["method"] for c in bot_calls] == ["GET", "POST", "PATCH"]
        assert bot_calls[1]["url"] == "https://discord.com/api/v10/channels/12345/messages"
        assert bot_calls[1]["body"] == {"content": expected_plain}
        assert bot_calls[2]["url"] == "https://discord.com/api/v10/channels/12345/messages/bot-msg-1"
        assert bot_calls[2]["headers"]["authorization"] == "Bot test-bot-token"
        assert bot_calls[2]["body"] == {"content": rich_md}

        # 5. Bot PATCH failure logs warning and returns True; empty-stripped content ("---") posts directly.
        bot_patch_fail_calls: list[tuple[str, Any]] = []

        def _urlopen_bot_patch_fail(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            bot_patch_fail_calls.append((req.get_method(), body))
            if req.get_method() == "PATCH":
                raise urllib.error.URLError("transient")
            return _FakeResp({"id": "bot-msg-2"})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_bot_patch_fail)
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert (
                dispatch_brief_discord_message(12345, rich_md, secrets_path=None, use_webhook=False)
                is True
            )
        assert "Failed to restore markdown after push preview" in caplog.text
        assert bot_patch_fail_calls == [
            ("POST", {"content": expected_plain}),
            ("PATCH", {"content": rich_md}),
        ]

        bot_patch_fail_calls.clear()
        assert dispatch_brief_discord_message(12345, "---", secrets_path=None, use_webhook=False) is True
        assert bot_patch_fail_calls == [("POST", {"content": "---"})]
    finally:
        clear_webhook_cache()


def test_extract_embed_push_preview_and_embed_only_post_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    clear_webhook_cache()
    monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot-token")

    # 1. Helper unit coverage: title + desc, title-only, desc-only, empty, truncation.
    assert watchdog._extract_embed_push_preview(None) == ""
    assert watchdog._extract_embed_push_preview([]) == ""
    assert watchdog._extract_embed_push_preview([{"color": 0xD4A017}]) == ""
    assert (
        watchdog._extract_embed_push_preview(
            [
                {
                    "title": "**Morning Brief**",
                    "description": "---\n\n• **8:05am** [Dentist](https://example.com)\nSecond line",
                }
            ]
        )
        == "Morning Brief \u2014 \u2022 8:05am Dentist"
    )
    assert watchdog._extract_embed_push_preview([{"title": "**Title Only**"}]) == "Title Only"
    assert (
        watchdog._extract_embed_push_preview([{"description": "\n`Code` update"}])
        == "Code update"
    )
    truncated = watchdog._extract_embed_push_preview(
        [{"title": "Header", "description": "word " * 50}],
        max_chars=40,
    )
    assert len(truncated) <= 40
    assert truncated.endswith("...")

    sample_embed = {
        "title": "**Morning Brief**",
        "description": "Today starts at **8:05am** with [Alice](https://example.com).",
        "color": 0xD4A017,
    }
    sample_components = [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 2,
                    "label": "Archive",
                    "custom_id": "brief_fyi:archive:1",
                }
            ],
        }
    ]
    expected_preview = "Morning Brief \u2014 Today starts at 8:05am with Alice."

    class _FakeResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

    try:
        # 2. Webhook embed-only with components: POST plain text (?wait=true, no embeds/components),
        #    then PATCH content="" + embeds + components (?with_components=true).
        wh_calls: list[dict[str, Any]] = []

        def _urlopen_wh(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            wh_calls.append({"method": req.get_method(), "url": req.full_url, "body": body})
            if req.get_method() == "POST":
                return _FakeResp({"id": "wh-emb-preview-1"})
            return _FakeResp({"id": "wh-emb-preview-1", "content": ""})

        monkeypatch.setenv(
            "BRIEF_DISCORD_WEBHOOK_URL",
            "https://discord.com/api/webhooks/902/tok-902?thread_id=88",
        )
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_wh)
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                webhook_avatar_url="https://example.com/brief.png",
                embeds=[sample_embed],
                components=sample_components,
            )
            is True
        )
        assert len(wh_calls) == 2
        assert wh_calls[0]["method"] == "POST"
        assert (
            wh_calls[0]["url"]
            == "https://discord.com/api/webhooks/902/tok-902?thread_id=88&wait=true"
        )
        assert wh_calls[0]["body"] == {
            "username": "BRIEF",
            "avatar_url": "https://example.com/brief.png",
            "content": expected_preview,
            "allowed_mentions": {"parse": []},
        }
        assert wh_calls[1]["method"] == "PATCH"
        assert (
            wh_calls[1]["url"]
            == "https://discord.com/api/webhooks/902/tok-902/messages/wh-emb-preview-1?thread_id=88&with_components=true"
        )
        assert wh_calls[1]["body"] == {
            "content": "",
            "embeds": [sample_embed],
            "components": sample_components,
        }

        # 3. Webhook embed-only without components omits with_components on PATCH too.
        wh_calls.clear()
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                embeds=[sample_embed],
            )
            is True
        )
        assert len(wh_calls) == 2
        assert (
            wh_calls[1]["url"]
            == "https://discord.com/api/webhooks/902/tok-902/messages/wh-emb-preview-1?thread_id=88"
        )
        assert wh_calls[1]["body"] == {
            "content": "",
            "embeds": [sample_embed],
        }

        # 4. Embed without title/description skips preview trick and does single POST.
        wh_calls.clear()
        assert (
            dispatch_brief_discord_message(
                12345,
                "",
                secrets_path=None,
                embeds=[{"color": 0x123456}],
            )
            is True
        )
        assert len(wh_calls) == 1
        assert wh_calls[0]["method"] == "POST"
        assert wh_calls[0]["body"] == {"username": "BRIEF", "embeds": [{"color": 0x123456}]}

        # 5. Bot-fallback (403 on webhook lookup) POSTs plain-text preview then PATCHes embeds + components.
        monkeypatch.delenv("BRIEF_DISCORD_WEBHOOK_URL", raising=False)
        bot_calls: list[dict[str, Any]] = []

        def _urlopen_bot(req: urllib.request.Request, timeout: float = 0.0) -> _FakeResp:
            del timeout
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            headers = {k.lower(): v for k, v in req.header_items()}
            bot_calls.append(
                {
                    "method": req.get_method(),
                    "url": req.full_url,
                    "headers": headers,
                    "body": body,
                }
            )
            if req.get_method() == "GET" and req.full_url.endswith("/webhooks"):
                raise urllib.error.HTTPError(
                    req.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}")
                )
            if req.get_method() == "POST":
                return _FakeResp({"id": "bot-emb-preview-1"})
            return _FakeResp({"id": "bot-emb-preview-1", "content": ""})

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_bot)
        assert (
            dispatch_brief_discord_message(
                54321,
                "",
                secrets_path=None,
                embeds=[sample_embed],
                components=sample_components,
            )
            is True
        )
        assert [c["method"] for c in bot_calls] == ["GET", "POST", "PATCH"]
        assert bot_calls[1]["url"] == "https://discord.com/api/v10/channels/54321/messages"
        assert bot_calls[1]["body"] == {
            "content": expected_preview,
            "allowed_mentions": {"parse": []},
        }
        assert (
            bot_calls[2]["url"]
            == "https://discord.com/api/v10/channels/54321/messages/bot-emb-preview-1"
        )
        assert bot_calls[2]["headers"]["authorization"] == "Bot test-bot-token"
        assert bot_calls[2]["body"] == {
            "content": "",
            "embeds": [sample_embed],
            "components": sample_components,
        }
    finally:
        clear_webhook_cache()


def test_send_brief_typing_indicator_success_validation_and_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import urllib.error

    assert "send_brief_typing_indicator" in watchdog.__all__
    assert "BriefTypingHeartbeat" in watchdog.__all__

    # 1. Invalid / non-positive channel_id returns False without resolving token or calling urlopen.
    def _forbid_resolve(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("_resolve_discord_bot_token should not be called for invalid channel_id")

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("urlopen should not be called")

    monkeypatch.setattr(watchdog, "_resolve_discord_bot_token", _forbid_resolve)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    for bad_id in (0, -1, "not-an-int", None, True, False):
        assert send_brief_typing_indicator(bad_id, secrets_path=None) is False  # type: ignore[arg-type]

    monkeypatch.undo()
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    # 2. Missing bot token returns False without calling urlopen.
    missing_secrets = tmp_path / "missing_secrets.json"
    assert send_brief_typing_indicator(123456, secrets_path=missing_secrets) is False

    # 3. Valid token sends POST /channels/{id}/typing with Bot auth and empty body.
    captured: list[dict[str, Any]] = []

    class _FakeEmptyResp:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return b""

    def _fake_urlopen_ok(req: urllib.request.Request, timeout: float = 0.0) -> _FakeEmptyResp:
        captured.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "headers": {k.lower(): v for k, v in req.header_items()},
                "data": req.data,
                "timeout": timeout,
            }
        )
        return _FakeEmptyResp()

    secrets_file = tmp_path / "env.json"
    secrets_file.write_text(json.dumps({"DISCORD_BOT_TOKEN": "secret-typing-tok"}), encoding="utf-8")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen_ok)

    assert send_brief_typing_indicator(987654, secrets_path=secrets_file, timeout=3.5) is True
    assert captured == [
        {
            "url": "https://discord.com/api/v10/channels/987654/typing",
            "method": "POST",
            "headers": {
                "authorization": "Bot secret-typing-tok",
                "user-agent": watchdog._DISCORD_USER_AGENT,
            },
            "data": b"",
            "timeout": 3.5,
        }
    ]

    # 4. Network / HTTP failures return False cleanly without raising.
    for exc in (
        urllib.error.HTTPError("https://discord.com/api/v10/channels/987654/typing", 429, "Rate Limited", {}, io.BytesIO(b"")),
        urllib.error.URLError("network down"),
        TimeoutError("timed out"),
        OSError("socket closed"),
    ):
        def _fake_urlopen_err(*_args: Any, _exc: Exception = exc, **_kwargs: Any) -> Any:
            raise _exc

        monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen_err)
        assert send_brief_typing_indicator(987654, secrets_path=secrets_file) is False


def test_brief_typing_heartbeat_lifecycle_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time

    calls: list[tuple[int, Any, float]] = []
    tick_event = threading.Event()

    def _fake_send(
        channel_id: int,
        *,
        secrets_path: Path | str | None = watchdog.DEFAULT_SECRETS_PATH,
        timeout: float = 5.0,
    ) -> bool:
        calls.append((channel_id, secrets_path, timeout))
        if len(calls) >= 3:
            tick_event.set()
        return True

    monkeypatch.setattr(watchdog, "send_brief_typing_indicator", _fake_send)

    # 1. dry_run=True and invalid channel_id do not send or spawn threads.
    with BriefTypingHeartbeat(12345, dry_run=True, interval_seconds=0.02) as hb_dry:
        assert hb_dry._thread is None
    with BriefTypingHeartbeat(0, dry_run=False, interval_seconds=0.02) as hb_zero:
        assert hb_zero._thread is None
    with BriefTypingHeartbeat(-10, dry_run=False, interval_seconds=0.02) as hb_neg:
        assert hb_neg._thread is None
    assert calls == []

    # 2. Active heartbeat fires immediately on enter, refreshes on daemon thread, and stops on exit.
    with BriefTypingHeartbeat(555111, interval_seconds=0.02, timeout=2.5) as hb:
        assert hb._thread is not None
        assert hb._thread.daemon is True
        assert tick_event.wait(timeout=1.5), f"Expected >=3 typing calls, got {len(calls)}"

    count_at_exit = len(calls)
    assert count_at_exit >= 3
    assert calls[0] == (555111, watchdog.DEFAULT_SECRETS_PATH, 2.5)
    assert hb._thread is None
    time.sleep(0.08)
    assert len(calls) == count_at_exit

    # 3. Exceptions inside context propagate normally while stopping heartbeat cleanly,
    #    and exceptions from send_brief_typing_indicator are swallowed.
    def _boom_send(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("typing transport boom")

    monkeypatch.setattr(watchdog, "send_brief_typing_indicator", _boom_send)
    with (
        pytest.raises(ValueError, match="inner failure"),
        BriefTypingHeartbeat(555111, interval_seconds=0.02) as hb_err,
    ):
        assert hb_err._thread is not None
        time.sleep(0.05)
        raise ValueError("inner failure")
    assert hb_err._thread is None



