"""Unit tests for BRIEF read-only Gmail and Calendar watermark watchers."""

from __future__ import annotations

import base64
import io
import json
import logging
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Self

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.config import BriefConfig
from tools.brief.queue import BriefQueue
from tools.brief.watchers import (
    CALENDAR_API_BASE,
    GMAIL_API_BASE,
    GOOGLE_TOKEN_URI,
    CalendarWatcher,
    CursorStore,
    GmailWatcher,
    GoogleReadonlyApiClient,
    _extract_gmail_body_text,
    call_with_backoff,
    classify_gmail_filter,
    resolve_readonly_oauth_credentials,
    should_prefilter_gmail,
    touch_heartbeat,
)


class MockHttpError(Exception):
    """Minimal HTTP error carrying status code for mocked API clients."""

    def __init__(self, code: int, message: str = "http error") -> None:
        super().__init__(f"HTTP {code}: {message}")
        self.code = code
        self.status_code = code


class FakeApiClient:
    """Method-aware GET-only mock for Gmail and Calendar API endpoints."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        copied = dict(params or {})
        self.calls.append((url, copied))
        return self._handler(url, copied)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _make_config(tmp_path: Path) -> BriefConfig:
    return BriefConfig(
        allowlisted_emails=["owner@example.com"],
        dry_run=True,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )


def test_cursor_store_atomic_persistence_and_heartbeat(tmp_path: Path) -> None:
    cursors_path = tmp_path / "nested" / "cursors.json"
    store = CursorStore(cursors_path)

    # Missing file fails gracefully to empty dict
    assert store.load() == {}

    store.save({"gmail_history_id": "100"})
    assert store.load() == {"gmail_history_id": "100"}

    updated = store.update({"calendar_sync_token": "sync-1"})
    assert updated == {"gmail_history_id": "100", "calendar_sync_token": "sync-1"}
    assert store.get("calendar_sync_token") == "sync-1"

    # Temp files are cleaned up after atomic os.replace
    leftover_tmps = list(cursors_path.parent.glob("*.tmp*"))
    assert leftover_tmps == []

    hb_path = touch_heartbeat(tmp_path / "heartbeats", "gmail_watcher", now=1795490000.25)
    assert hb_path == tmp_path / "heartbeats" / "gmail_watcher.hb"
    assert float(hb_path.read_text(encoding="utf-8").strip()) == pytest.approx(1795490000.25)


def test_resolve_readonly_oauth_credentials_precedence_and_get_only_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readonly_path = tmp_path / "brief_readonly_token.json"
    fallback_path = tmp_path / "google_oauth.json"
    fallback_path.write_text(
        json.dumps(
            {
                "client_id": "fallback-cid",
                "client_secret": "fallback-csec",
                "refresh_token": "fallback-rtok",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr("tools.brief.watchers.DEFAULT_BRIEF_READONLY_TOKEN_PATH", readonly_path)
    monkeypatch.setattr("tools.brief.watchers.DEFAULT_GOOGLE_OAUTH_PATH", fallback_path)

    seen_requests: list[tuple[str, str, bytes | None]] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 15.0) -> _FakeResp:
        seen_requests.append((req.get_method(), req.full_url, req.data))
        if req.full_url == GOOGLE_TOKEN_URI:
            body = req.data.decode("utf-8") if req.data else ""
            if "fallback-rtok" in body:
                return _FakeResp({"access_token": "tok-fallback", "expires_in": 3600})
            return _FakeResp({"access_token": "tok-readonly", "expires_in": 3600})
        return _FakeResp({"historyId": "999", "emailAddress": "brief-bot@example.com"})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # Falls back to google_oauth.json when brief_readonly_token.json does not exist
    creds_fb = resolve_readonly_oauth_credentials(now_fn=lambda: 1000.0)
    assert creds_fb["access_token"] == "tok-fallback"
    assert creds_fb["credentials_path"] == str(fallback_path)

    # Prefers brief_readonly_token.json once present
    readonly_path.write_text(
        json.dumps(
            {
                "client_id": "ro-cid",
                "client_secret": "ro-csec",
                "refresh_token": "ro-rtok",
            }
        ),
        encoding="utf-8",
    )
    creds_ro = resolve_readonly_oauth_credentials(now_fn=lambda: 1000.0)
    assert creds_ro["access_token"] == "tok-readonly"
    assert creds_ro["credentials_path"] == str(readonly_path)

    # GoogleReadonlyApiClient only executes GET requests against Gmail/Calendar
    client = GoogleReadonlyApiClient(now_fn=lambda: 1000.0)
    profile = client.get(f"{GMAIL_API_BASE}/users/me/profile")
    assert profile["historyId"] == "999"
    api_methods = [m for m, url, _ in seen_requests if url != GOOGLE_TOKEN_URI]
    assert api_methods == ["GET"]


def test_resolve_readonly_oauth_config_isolation_permissions_and_watcher_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    readonly_path = tmp_path / "brief_readonly_token.json"
    fallback_path = tmp_path / "google_oauth.json"
    explicit_path = tmp_path / "explicit_oauth.json"

    fallback_path.write_text(
        json.dumps(
            {
                "client_id": "fb-cid",
                "client_secret": "fb-csec",
                "refresh_token": "fb-rtok",
            }
        ),
        encoding="utf-8",
    )
    fallback_path.chmod(0o600)

    explicit_path.write_text(
        json.dumps(
            {
                "client_id": "exp-cid",
                "client_secret": "exp-csec",
                "refresh_token": "exp-rtok",
            }
        ),
        encoding="utf-8",
    )
    explicit_path.chmod(0o600)

    monkeypatch.setattr("tools.brief.watchers.DEFAULT_GOOGLE_OAUTH_PATH", fallback_path)

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

        def read(self) -> bytes:
            return self._buf.read()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 15.0) -> _FakeResp:
        if req.full_url == GOOGLE_TOKEN_URI:
            body = req.data.decode("utf-8") if req.data else ""
            if "ro-rtok" in body:
                return _FakeResp({"access_token": "tok-ro", "expires_in": 3600})
            if "exp-rtok" in body:
                return _FakeResp({"access_token": "tok-exp", "expires_in": 3600})
            return _FakeResp({"access_token": "tok-fb", "expires_in": 3600})
        if req.full_url.endswith("/users/me/profile"):
            return _FakeResp({"historyId": "321", "emailAddress": "brief@example.com"})
        if "/calendars/primary/events" in req.full_url:
            return _FakeResp({"nextSyncToken": "sync-321", "items": []})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # 1. Missing readonly_token_path with allow_shared_readonly_fallback=False refuses shared fallback
    strict_cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        readonly_token_path=readonly_path,
        allow_shared_readonly_fallback=False,
        state_dir=tmp_path / "state_strict",
        memory_dir=tmp_path / "mem_strict",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    with pytest.raises(RuntimeError, match="allow_shared_readonly_fallback is disabled"):
        resolve_readonly_oauth_credentials(config=strict_cfg, now_fn=lambda: 1000.0)

    # 2. Missing readonly_token_path with allow_shared_readonly_fallback=True falls back cleanly
    permissive_cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        readonly_token_path=readonly_path,
        allow_shared_readonly_fallback=True,
        state_dir=tmp_path / "state_fb",
        memory_dir=tmp_path / "mem_fb",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    fb_creds = resolve_readonly_oauth_credentials(config=permissive_cfg, now_fn=lambda: 1000.0)
    assert fb_creds["access_token"] == "tok-fb"
    assert fb_creds["credentials_path"] == str(fallback_path)
    assert fb_creds["used_shared_fallback"] is True

    # 3. Overly permissive mode (> 0600) on readonly_token_path logs a warning; 0600 does not
    readonly_path.write_text(
        json.dumps(
            {
                "client_id": "ro-cid",
                "client_secret": "ro-csec",
                "refresh_token": "ro-rtok",
            }
        ),
        encoding="utf-8",
    )
    readonly_path.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="tools.brief.watchers"):
        ro_creds_warn = resolve_readonly_oauth_credentials(
            config=strict_cfg,
            now_fn=lambda: 1000.0,
        )
    assert ro_creds_warn["access_token"] == "tok-ro"
    assert ro_creds_warn["credentials_path"] == str(readonly_path)
    assert ro_creds_warn["used_shared_fallback"] is False
    assert any("expected 0600" in rec.message for rec in caplog.records)

    caplog.clear()
    readonly_path.chmod(0o600)
    with caplog.at_level(logging.WARNING, logger="tools.brief.watchers"):
        ro_creds_clean = resolve_readonly_oauth_credentials(
            config=strict_cfg,
            now_fn=lambda: 1000.0,
        )
    assert ro_creds_clean["access_token"] == "tok-ro"
    assert not any("expected 0600" in rec.message for rec in caplog.records)

    # 4. GmailWatcher & CalendarWatcher respect config and explicit oauth_path overrides
    queue = BriefQueue(strict_cfg.db_path, allowlisted_senders=strict_cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(strict_cfg.cursors_path)

    gmail_watcher = GmailWatcher(queue, cursors, strict_cfg, now_fn=lambda: 1000.0)
    assert gmail_watcher.api_client.config is strict_cfg
    assert gmail_watcher.poll_once()["history_id"] == "321"

    cal_watcher = CalendarWatcher(
        queue,
        cursors,
        strict_cfg,
        oauth_path=explicit_path,
        now_fn=lambda: 1000.0,
    )
    assert cal_watcher.api_client.credentials_path == explicit_path
    assert cal_watcher.api_client._get_token() == "tok-exp"
    assert cal_watcher.poll_once()["sync_token"] == "sync-321"


def test_should_prefilter_gmail_precedence_and_header_formats() -> None:
    own = ["brief-inbox@example.com"]
    allowlist = ["owner@example.com"]

    # System/folder labels always drop first
    assert should_prefilter_gmail(["INBOX", "SENT"], {}, "school-office@example.org", own) == (
        True,
        "label:SENT",
    )
    assert should_prefilter_gmail(["DRAFT"], {}, "owner@example.com", own) == (True, "label:DRAFT")
    assert should_prefilter_gmail(["TRASH"], {}, "owner@example.com", own) == (True, "label:TRASH")
    assert should_prefilter_gmail(["SPAM"], {}, "owner@example.com", own) == (True, "label:SPAM")

    # Own sender address always drops (even with display name & mixed case)
    assert should_prefilter_gmail(
        ["INBOX"],
        {},
        "BRIEF Bot <Brief-Inbox@Example.COM>",
        own,
        allowlisted_emails=allowlist,
    ) == (True, "own_sender")

    # Category labels drop
    for cat in ("CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"):
        assert should_prefilter_gmail(["INBOX", cat], {}, "school-office@example.org", own) == (
            True,
            f"label:{cat}",
        )

    # Primary List-Unsubscribe mail from non-allowlisted senders survives as snippet_only (not dropped)
    gmail_headers = [
        {"name": "From", "value": "Deals <deals@example.com>"},
        {"name": "List-Unsubscribe", "value": "<mailto:unsub@example.com>"},
    ]
    assert classify_gmail_filter(
        ["INBOX"],
        gmail_headers,
        "Deals <deals@example.com>",
        own,
        allowlisted_emails=allowlist,
    ) == ("snippet_only", "list_unsubscribe")
    assert should_prefilter_gmail(
        ["INBOX"],
        gmail_headers,
        "Deals <deals@example.com>",
        own,
        allowlisted_emails=allowlist,
    ) == (False, "list_unsubscribe")

    # Allowlisted sender bypasses List-Unsubscribe (dict header format, case-insensitive)
    assert should_prefilter_gmail(
        ["INBOX"],
        {"list-unsubscribe": "<https://example.com/unsub>"},
        "Owner <OWNER@EXAMPLE.COM>",
        own,
        allowlisted_emails=allowlist,
    ) == (False, "")

    # Regular external message survives
    assert should_prefilter_gmail(
        ["INBOX", "IMPORTANT"],
        [{"name": "Subject", "value": "Early Dismissal"}],
        "School Office <school-office@example.org>",
        own,
        allowlisted_emails=allowlist,
    ) == (False, "")


def test_classify_gmail_filter_two_tier_domain_and_vip_rules() -> None:
    own = ["brief-inbox@example.com"]
    allowlist = ["owner@example.com"]
    vip = ["coach@team.example.org"]
    domain_allowlist = ["konstella.com", "@SchoolPortal.EDU"]
    blocked = ["marketing.example", ".spammer.net"]

    # Blocked domain (exact + subdomain) drops even without List-Unsubscribe or if VIP
    assert classify_gmail_filter(
        ["INBOX"],
        {},
        "Offers <promo@marketing.example>",
        own,
        blocked_domains=blocked,
    ) == ("drop", "blocked_domain:marketing.example")
    assert classify_gmail_filter(
        ["INBOX"],
        {},
        "Sub <bounce@mail.marketing.example>",
        own,
        blocked_domains=blocked,
    ) == ("drop", "blocked_domain:marketing.example")
    assert classify_gmail_filter(
        ["INBOX"],
        {},
        "Spoof <vip@spammer.net>",
        own,
        vip_senders=["vip@spammer.net"],
        blocked_domains=blocked,
    ) == ("drop", "blocked_domain:spammer.net")

    # Lookalike domain must NOT match dot-boundary rule for blocked or allowlisted domains
    assert classify_gmail_filter(
        ["INBOX"],
        {"List-Unsubscribe": "<mailto:u@evilmarketing.example>"},
        "News <news@evilmarketing.example>",
        own,
        blocked_domains=blocked,
    ) == ("snippet_only", "list_unsubscribe")
    assert classify_gmail_filter(
        ["INBOX"],
        {"List-Unsubscribe": "<mailto:u@evilkonstella.com>"},
        "Phish <alerts@evilkonstella.com>",
        own,
        automated_domain_allowlist=domain_allowlist,
    ) == ("snippet_only", "list_unsubscribe")

    # Allowlisted portal domain (exact and subdomain) passes full even with List-Unsubscribe
    assert classify_gmail_filter(
        ["INBOX"],
        {"List-Unsubscribe": "<https://konstella.com/unsub>"},
        "Konstella <no-reply@konstella.com>",
        own,
        automated_domain_allowlist=domain_allowlist,
    ) == ("full", "")
    assert classify_gmail_filter(
        ["INBOX"],
        {"List-Unsubscribe": "<https://konstella.com/unsub>"},
        "Konstella <alerts@notify.konstella.com>",
        own,
        automated_domain_allowlist=domain_allowlist,
    ) == ("full", "")

    # VIP sender passes full even with List-Unsubscribe
    assert classify_gmail_filter(
        ["INBOX"],
        {"List-Unsubscribe": "<mailto:unsub@team.example.org>"},
        "Coach <COACH@team.example.org>",
        own,
        allowlisted_emails=allowlist,
        vip_senders=vip,
    ) == ("full", "")


def test_gmail_watcher_two_tier_prefilter_envelopes(tmp_path: Path) -> None:
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        vip_senders=["teacher@school.example.org"],
        automated_domain_allowlist=["konstella.com"],
        blocked_domains=["marketing.example"],
        dry_run=True,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    cursors.save({"gmail_history_id": "100"})

    long_snippet = "A" * 350
    messages: dict[str, dict[str, Any]] = {
        "m-promo": {
            "id": "m-promo",
            "threadId": "t-promo",
            "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
            "internalDate": "1795490100000",
            "payload": {
                "headers": [{"name": "From", "value": "Sales <sales@shop.example>"}],
                "mimeType": "text/plain",
                "body": {"data": _b64("Big sale")},
            },
        },
        "m-blocked": {
            "id": "m-blocked",
            "threadId": "t-blocked",
            "labelIds": ["INBOX"],
            "internalDate": "1795490101000",
            "payload": {
                "headers": [{"name": "From", "value": "Blaster <hi@mail.marketing.example>"}],
                "mimeType": "text/plain",
                "body": {"data": _b64("Blocked body")},
            },
        },
        "m-konstella-sub": {
            "id": "m-konstella-sub",
            "threadId": "t-konstella",
            "labelIds": ["INBOX"],
            "internalDate": "1795490102000",
            "snippet": "Short snippet",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Konstella <notify@mail.konstella.com>"},
                    {"name": "Subject", "value": "Volunteer Sign-Up"},
                    {"name": "List-Unsubscribe", "value": "<https://konstella.com/u>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("FULL_KONSTELLA_BODY: Classroom snack shift tomorrow.")},
            },
        },
        "m-vip": {
            "id": "m-vip",
            "threadId": "t-vip",
            "labelIds": ["INBOX"],
            "internalDate": "1795490103000",
            "snippet": "VIP snippet",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Ms. Lee <teacher@school.example.org>"},
                    {"name": "Subject", "value": "Field Trip Permission"},
                    {"name": "List-Unsubscribe", "value": "<mailto:u@school.example.org>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("FULL_VIP_BODY: Sign permission slip by Friday.")},
            },
        },
        "m-unknown-unsub": {
            "id": "m-unknown-unsub",
            "threadId": "t-unknown",
            "labelIds": ["INBOX"],
            "internalDate": "1795490104000",
            "snippet": long_snippet,
            "payload": {
                "headers": [
                    {"name": "From", "value": "Digest <news@unknown-newsletter.example>"},
                    {"name": "Subject", "value": "Weekly Digest"},
                    {"name": "List-Unsubscribe", "value": "<mailto:unsub@unknown-newsletter.example>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("FULL_NEWSLETTER_BODY_MUST_NOT_APPEAR")},
            },
        },
    }

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/users/me/history"):
            return {
                "historyId": "110",
                "history": [
                    {
                        "messagesAdded": [
                            {"message": {"id": "m-promo"}},
                            {"message": {"id": "m-blocked"}},
                            {"message": {"id": "m-konstella-sub"}},
                            {"message": {"id": "m-vip"}},
                            {"message": {"id": "m-unknown-unsub"}},
                        ]
                    }
                ],
            }
        if "/users/me/messages/" in url:
            return messages[url.rsplit("/", 1)[-1]]
        raise AssertionError(f"Unexpected URL: {url}")

    watcher = GmailWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )
    res = watcher.poll_once()
    assert res["status"] == "ok"
    assert res["filtered"] == 2
    assert res["enqueued"] == 3

    events = {}
    while (ev := queue.claim_next_event(now=1795490300.0)) is not None:
        events[ev["external_id"]] = ev

    assert set(events.keys()) == {"m-konstella-sub", "m-vip", "m-unknown-unsub"}
    assert "FULL_KONSTELLA_BODY: Classroom snack shift tomorrow." in events["m-konstella-sub"]["body"]
    assert "Filter: primary_list_unsubscribe_snippet_only" not in events["m-konstella-sub"]["body"]

    assert "FULL_VIP_BODY: Sign permission slip by Friday." in events["m-vip"]["body"]
    assert "Filter: primary_list_unsubscribe_snippet_only" not in events["m-vip"]["body"]

    snippet_body = events["m-unknown-unsub"]["body"]
    assert "Subject: Weekly Digest" in snippet_body
    assert "From: Digest <news@unknown-newsletter.example>" in snippet_body
    assert (
        "Filter: primary_list_unsubscribe_snippet_only "
        "(default bias: IGNORE unless genuinely actionable)"
    ) in snippet_body
    assert "FULL_NEWSLETTER_BODY_MUST_NOT_APPEAR" not in snippet_body
    snippet_tail = snippet_body.rsplit("\n\n", 1)[-1]
    assert len(snippet_tail) == 300
    assert snippet_tail.endswith("...")


def test_gmail_watcher_startup_zero_backfill_incremental_prefilter_and_404_skip(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    alerts: list[str] = []

    messages: dict[str, dict[str, Any]] = {
        "m-survive": {
            "id": "m-survive",
            "threadId": "thread-school-1",
            "labelIds": ["INBOX", "UNREAD"],
            "internalDate": "1795490100000",
            "snippet": "Early dismissal",
            "payload": {
                "headers": [
                    {"name": "From", "value": "School Office <school-office@example.org>"},
                    {"name": "Subject", "value": "Early Dismissal Today"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("Pickup moved to 1:30 PM PT.")},
            },
        },
        "m-promo": {
            "id": "m-promo",
            "threadId": "thread-promo-1",
            "labelIds": ["INBOX", "CATEGORY_PROMOTIONS"],
            "internalDate": "1795490101000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Promo <promo@example.com>"},
                    {"name": "Subject", "value": "Sale"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("50% off")},
            },
        },
        "m-owner": {
            "id": "m-owner",
            "threadId": "thread-owner-1",
            "labelIds": ["INBOX"],
            "internalDate": "1795490102000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Owner <owner@example.com>"},
                    {"name": "Subject", "value": "Check in"},
                    {"name": "List-Unsubscribe", "value": "<mailto:u@example.com>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64("Please track this.")},
            },
        },
    }

    phase = {"step": "startup"}

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/users/me/profile"):
            return {"historyId": "500", "emailAddress": "brief-inbox@example.com"}
        if url.endswith("/users/me/history"):
            assert params["startHistoryId"] == "500"
            assert params["historyTypes"] == "messageAdded"
            if params.get("pageToken") is None:
                return {
                    "historyId": "505",
                    "nextPageToken": "page-2",
                    "history": [
                        {"messagesAdded": [{"message": {"id": "m-survive"}}]},
                        {"messagesAdded": [{"message": {"id": "m-deleted"}}]},
                    ],
                }
            return {
                "historyId": "510",
                "history": [
                    # Duplicate m-survive across pages should be deduplicated
                    {"messagesAdded": [{"message": {"id": "m-survive"}}]},
                    {"messagesAdded": [{"message": {"id": "m-promo"}}]},
                    {"messagesAdded": [{"message": {"id": "m-owner"}}]},
                ],
            }
        if "/users/me/messages/" in url:
            msg_id = url.rsplit("/", 1)[-1]
            if msg_id == "m-deleted":
                raise MockHttpError(404, "message deleted mid-poll")
            return messages[msg_id]
        raise AssertionError(f"Unexpected URL: {url}")

    client = FakeApiClient(_handler)
    watcher = GmailWatcher(
        queue,
        cursors,
        cfg,
        api_client=client,
        notify_fn=alerts.append,
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )

    # Startup watermark: saves historyId without emitting historical messages
    startup_res = watcher.poll_once()
    assert startup_res["status"] == "watermarked"
    assert startup_res["history_id"] == "500"
    assert cursors.load()["gmail_history_id"] == "500"
    assert cursors.load()["gmail_email_address"] == "brief-inbox@example.com"
    assert queue.get_queue_stats()["total"] == 0
    assert (cfg.heartbeats_dir / "gmail_watcher.hb").is_file()

    # Incremental poll: paginates, deduplicates, skips 404, prefilters promo, enqueues survivors
    phase["step"] = "incremental"
    inc_res = watcher.poll_once()
    assert inc_res["status"] == "ok"
    assert inc_res["enqueued"] == 2
    assert inc_res["filtered"] == 1
    assert inc_res["missing_404"] == 1
    assert cursors.load()["gmail_history_id"] == "510"
    assert alerts == []

    ev1 = queue.claim_next_event(now=1795490300.0)
    ev2 = queue.claim_next_event(now=1795490300.0)
    ev3 = queue.claim_next_event(now=1795490300.0)
    assert ev1 is not None
    assert ev1["source"] == "gmail"
    assert ev1["key"] == "thread-school-1"
    assert ev1["target_tag"] == "intake/gmail/thread-school-1"
    assert ev1["external_id"] == "m-survive"
    assert ev1["trusted"] is False
    assert "Pickup moved to 1:30 PM PT." in ev1["body"]

    assert ev2 is not None
    assert ev2["external_id"] == "m-owner"
    assert ev2["trusted"] is True
    assert ev3 is None


def test_gmail_watcher_cursor_not_advanced_on_queue_failure_and_404_410_recovery(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    cursors.save({"gmail_history_id": "200"})
    alerts: list[str] = []

    class FailingQueue(BriefQueue):
        def enqueue_event(self, *args: Any, **kwargs: Any) -> int | None:
            raise RuntimeError("disk full simulated")

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/users/me/history"):
            if params["startHistoryId"] == "200":
                return {
                    "historyId": "250",
                    "history": [{"messagesAdded": [{"message": {"id": "m-1"}}]}],
                }
            raise MockHttpError(404, "historyId too old")
        if url.endswith("/users/me/messages/m-1"):
            return {
                "id": "m-1",
                "threadId": "t-1",
                "labelIds": ["INBOX"],
                "payload": {
                    "headers": [{"name": "From", "value": "someone@example.com"}],
                },
            }
        if url.endswith("/users/me/profile"):
            return {"historyId": "900", "emailAddress": "brief@example.com"}
        raise AssertionError(f"Unexpected URL: {url}")

    bad_watcher = GmailWatcher(
        FailingQueue(cfg.db_path),
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        notify_fn=alerts.append,
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RuntimeError, match="disk full"):
        bad_watcher.poll_once()
    # Cursor MUST NOT advance if queue commit failed
    assert cursors.load()["gmail_history_id"] == "200"

    # Expired cursor (404/410) re-watermarks and sends PT gap alert
    cursors.save({"gmail_history_id": "100"})
    recovery_watcher = GmailWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        notify_fn=alerts.append,
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )
    res = recovery_watcher.poll_once()
    assert res["status"] == "rewatermarked"
    assert res["history_id"] == "900"
    assert cursors.load()["gmail_history_id"] == "900"
    assert len(alerts) == 1
    assert "PT" in alerts[0]
    assert "900" in alerts[0]


def test_gmail_watcher_backoff_retries_on_429_and_5xx(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    sleeps: list[float] = []
    attempts = {"count": 0}

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise MockHttpError(429, "rate limited")
        if attempts["count"] == 2:
            raise MockHttpError(503, "backend unavailable")
        return {"historyId": "777"}

    watcher = GmailWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        now_fn=lambda: 1795490200.0,
        sleep_fn=sleeps.append,
    )
    res = watcher.poll_once()
    assert res["status"] == "watermarked"
    assert res["history_id"] == "777"
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert all(delay > 0 for delay in sleeps)


def test_calendar_watcher_startup_incremental_cancelled_filtering_and_410_recovery(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    alerts: list[str] = []

    now_ts = 1795490000.0  # 2026-11-23 ~19:13 PT
    mode = {"phase": "startup"}

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        assert url == f"{CALENDAR_API_BASE}/calendars/primary/events"
        if mode["phase"] == "startup":
            if params.get("pageToken") is None:
                return {
                    "nextPageToken": "p2",
                    "items": [{"id": "hist-1", "status": "confirmed", "summary": "Old"}],
                }
            return {
                "nextSyncToken": "sync-100",
                "items": [{"id": "hist-2", "status": "confirmed", "summary": "Old 2"}],
            }

        if mode["phase"] == "incremental":
            if params.get("timeMin") is not None:
                return {"items": []}
            assert params.get("syncToken") == "sync-100"
            return {
                "nextSyncToken": "sync-200",
                "items": [
                    {
                        "id": "ev-past-cancelled-dt",
                        "status": "cancelled",
                        "updated": "2026-11-23T10:00:00Z",
                        "start": {"dateTime": "2026-11-20T10:00:00-08:00"},
                        "end": {"dateTime": "2026-11-20T11:00:00-08:00"},
                    },
                    {
                        "id": "ev-past-cancelled-allday",
                        "status": "cancelled",
                        "updated": "2026-11-23T10:00:00Z",
                        "start": {"date": "2026-11-21"},
                        "end": {"date": "2026-11-22"},
                    },
                    {
                        "id": "ev-future-cancelled",
                        "status": "cancelled",
                        "summary": "Cancelled Future Sync",
                        "updated": "2026-11-23T18:00:00Z",
                        "organizer": {"email": "owner@example.com"},
                        "start": {"dateTime": "2026-11-26T10:00:00-08:00"},
                        "end": {"dateTime": "2026-11-26T11:00:00-08:00"},
                    },
                    {
                        "id": "ev-updated-etag-fallback",
                        "status": "confirmed",
                        "etag": '"etag-99"',
                        "summary": "School Pickup Shift",
                        "creator": {"email": "school-office@example.org"},
                        "start": {"date": "2026-11-25"},
                        "end": {"date": "2026-11-26"},
                    },
                ],
            }

        if mode["phase"] == "expired":
            if params.get("syncToken") == "sync-200":
                raise MockHttpError(410, "Sync token is no longer valid")
            return {"nextSyncToken": "sync-300", "items": []}

        raise AssertionError(f"Unknown phase: {mode['phase']}")

    watcher = CalendarWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        notify_fn=alerts.append,
        now_fn=lambda: now_ts,
        sleep_fn=lambda _: None,
    )

    # 1. Startup watermark: paginates without emitting historical events
    res_start = watcher.poll_once()
    assert res_start["status"] == "watermarked"
    assert res_start["sync_token"] == "sync-100"
    assert cursors.load()["calendar_sync_token"] == "sync-100"
    assert queue.get_queue_stats()["total"] == 0
    assert (cfg.heartbeats_dir / "calendar_watcher.hb").is_file()

    # 2. Incremental poll: drops cancelled past timed/all-day events, keeps future cancelled + confirmed
    mode["phase"] = "incremental"
    res_inc = watcher.poll_once()
    assert res_inc["status"] == "ok"
    assert res_inc["enqueued"] == 2
    assert res_inc["filtered"] == 2
    assert cursors.load()["calendar_sync_token"] == "sync-200"

    c1 = queue.claim_next_event(now=now_ts + 10)
    c2 = queue.claim_next_event(now=now_ts + 10)
    c3 = queue.claim_next_event(now=now_ts + 10)
    assert c1 is not None and c2 is not None and c3 is None

    by_key = {c1["key"]: c1, c2["key"]: c2}
    future_ev = by_key["ev-future-cancelled"]
    assert future_ev["external_id"] == "ev-future-cancelled:2026-11-23T18:00:00Z"
    assert future_ev["target_tag"] == "intake/calendar/ev-future-cancelled"
    assert future_ev["trusted"] is True
    assert "PT" in future_ev["body"]

    etag_ev = by_key["ev-updated-etag-fallback"]
    assert etag_ev["external_id"] == 'ev-updated-etag-fallback:"etag-99"'
    assert etag_ev["trusted"] is False
    assert "all-day" in etag_ev["body"]

    # 3. HTTP 410 syncToken expiry: re-watermarks cleanly and sends PT alert
    mode["phase"] = "expired"
    res_exp = watcher.poll_once()
    assert res_exp["status"] == "rewatermarked"
    assert res_exp["sync_token"] == "sync-300"
    assert cursors.load()["calendar_sync_token"] == "sync-300"
    assert len(alerts) == 1
    assert "410" in alerts[0]
    assert "PT" in alerts[0]


def test_reader_mode_alerts_spool_to_outbox_pending_without_touching_outbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    from tools.brief.harness import DryRunHarness
    from tools.brief.router import BriefRouter

    called_outbox: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _forbidden_outbox(*args: Any, **kwargs: Any) -> None:
        called_outbox.append((args, kwargs))
        raise AssertionError("tools.outbox.queue_outbox_message must not be called in reader mode")

    fake_outbox_mod = types.ModuleType("tools.outbox")
    fake_outbox_mod.queue_outbox_message = _forbidden_outbox  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools.outbox", fake_outbox_mod)

    reader_cfg = BriefConfig(
        runtime_mode="reader",
        allowlisted_emails=["owner@example.com"],
        dry_run=False,
        state_dir=tmp_path / "reader" / "state",
        memory_dir=tmp_path / "reader" / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(reader_cfg.db_path, allowlisted_senders=reader_cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(reader_cfg.cursors_path)
    cursors.save({"gmail_history_id": "100"})

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        if url.endswith("/users/me/history"):
            raise MockHttpError(404, "historyId expired")
        if url.endswith("/users/me/profile"):
            return {"historyId": "900", "emailAddress": "brief@example.com"}
        raise AssertionError(f"Unexpected URL: {url}")

    watcher = GmailWatcher(
        queue,
        cursors,
        reader_cfg,
        api_client=FakeApiClient(_handler),
        notify_fn=None,
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )
    res = watcher.poll_once()
    assert res["status"] == "rewatermarked"
    assert called_outbox == []

    router = BriefRouter(
        reader_cfg,
        queue=queue,
        harness=DryRunHarness(),
        alert_fn=None,
        now_fn=lambda: 1795490250.0,
    )
    router._send_alert("[BRIEF] Router rate limit test alert")
    assert called_outbox == []

    assert list(reader_cfg.outbox_pending_dir.glob("*.tmp*")) == []
    spooled_files = sorted(reader_cfg.outbox_pending_dir.glob("*.json"))
    assert len(spooled_files) == 2

    records = [json.loads(p.read_text(encoding="utf-8")) for p in spooled_files]
    assert all(rec["kind"] == "alert" for rec in records)
    assert all(rec["urgent"] is True for rec in records)
    assert all(rec["event"] is None for rec in records)
    texts = "\n".join(rec["text"] for rec in records)
    assert "Gmail history cursor expired" in texts
    assert "[BRIEF] Router rate limit test alert" in texts

    # Verify 'all' mode continues to call tools.outbox.queue_outbox_message directly
    all_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    all_outbox_mod = types.ModuleType("tools.outbox")
    all_outbox_mod.queue_outbox_message = (  # type: ignore[attr-defined]
        lambda *args, **kwargs: all_calls.append((args, kwargs))
    )
    monkeypatch.setitem(sys.modules, "tools.outbox", all_outbox_mod)

    all_cfg = BriefConfig(
        runtime_mode="all",
        allowlisted_emails=["owner@example.com"],
        dry_run=False,
        state_dir=tmp_path / "all" / "state",
        memory_dir=tmp_path / "all" / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    all_queue = BriefQueue(all_cfg.db_path, allowlisted_senders=all_cfg.allowlisted_emails)
    all_queue.init_db()
    all_watcher = GmailWatcher(
        all_queue,
        CursorStore(all_cfg.cursors_path),
        all_cfg,
        api_client=FakeApiClient(_handler),
        notify_fn=None,
        now_fn=lambda: 1795490300.0,
        sleep_fn=lambda _: None,
    )
    all_watcher._notify("[BRIEF] All-mode watcher alert")
    all_router = BriefRouter(
        all_cfg,
        queue=all_queue,
        harness=DryRunHarness(),
        alert_fn=None,
        now_fn=lambda: 1795490350.0,
    )
    all_router._send_alert("[BRIEF] All-mode router alert")

    assert len(all_calls) == 2
    assert all_calls[0][0] == (str(all_cfg.channel_id), "[BRIEF] All-mode watcher alert")
    assert all_calls[0][1] == {"source_turn": "brief-watcher"}
    assert all_calls[1][0] == (str(all_cfg.channel_id), "[BRIEF] All-mode router alert")
    assert all_calls[1][1] == {"source_turn": "brief-router"}
    assert not all_cfg.outbox_pending_dir.exists()


def test_extract_gmail_body_text_html_parser_preserves_generics_and_inequalities() -> None:
    html_body = (
        "<html><head><style>body { color: red; }</style></head>"
        "<body>"
        "<!-- hidden comment -->"
        "<script>const secret = 'drop_me';</script>"
        "<noscript><p>Enable JS</p></noscript>"
        "<div>Hello</div><div>World</div>"
        "<p>Use Vector<T>, Vector&lt;T&gt;, and Map<K, V> for &lt;div&gt;literal&lt;/div&gt;</p>"
        "<p>Deal price < $500"
    )
    payload = {
        "mimeType": "text/html",
        "body": {"data": _b64(html_body)},
    }

    extracted = _extract_gmail_body_text(payload)
    assert "drop_me" not in extracted
    assert "color: red" not in extracted
    assert "Enable JS" not in extracted
    assert "hidden comment" not in extracted
    assert "Hello World" in extracted
    assert "Vector<T>, Vector<T>, and Map<K, V>" in extracted
    assert "<div>literal</div>" in extracted
    assert extracted.endswith("Deal price < $500")


def test_extract_gmail_body_text_html_nested_noscript_and_malformed_endtag() -> None:
    html_body = (
        "<noscript><noscript>inner</noscript>outer</noscript></noscript>"
        "<custom-widget data-id='1'>Alpha</custom-widget><custom-widget data-id='2'>Beta</custom-widget>"
        "<p>Target < $500"
    )
    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/html", "body": {"data": _b64(html_body)}},
        ],
    }

    extracted = _extract_gmail_body_text(payload)
    assert extracted == "Alpha Beta Target < $500"


def test_call_with_backoff_transient_ssl_timeout_and_non_retryable_http_errors() -> None:
    sleeps: list[float] = []
    attempts = {"count": 0}

    def _flaky_transient() -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("connect timed out")
        if attempts["count"] == 2:
            raise ssl.SSLError("The handshake operation timed out")
        if attempts["count"] == 3:
            raise urllib.error.URLError(ssl.SSLError("TLS handshake timeout"))
        return "ok"

    assert (
        call_with_backoff(
            _flaky_transient,
            max_attempts=4,
            base_seconds=0.5,
            sleep_fn=sleeps.append,
            rng=lambda _a, _b: 0.0,
        )
        == "ok"
    )
    assert attempts["count"] == 4
    assert sleeps == [0.5, 1.0, 2.0]

    # URLError wrapping TimeoutError / string timeout also retries
    urlerr_attempts = {"count": 0}
    urlerr_sleeps: list[float] = []

    def _flaky_urlerr() -> str:
        urlerr_attempts["count"] += 1
        if urlerr_attempts["count"] == 1:
            raise urllib.error.URLError(TimeoutError("timed out"))
        if urlerr_attempts["count"] == 2:
            raise urllib.error.URLError("The handshake operation timed out")
        return "recovered"

    assert (
        call_with_backoff(
            _flaky_urlerr,
            max_attempts=3,
            base_seconds=0.25,
            sleep_fn=urlerr_sleeps.append,
            rng=lambda _a, _b: 0.0,
        )
        == "recovered"
    )
    assert urlerr_attempts["count"] == 3
    assert urlerr_sleeps == [0.25, 0.5]

    # Exhausting transient retries raises the underlying error
    always_ssl_sleeps: list[float] = []
    with pytest.raises(ssl.SSLError, match="handshake"):
        call_with_backoff(
            lambda: (_ for _ in ()).throw(ssl.SSLError("handshake failed")),
            max_attempts=3,
            base_seconds=0.1,
            sleep_fn=always_ssl_sleeps.append,
            rng=lambda _a, _b: 0.0,
        )
    assert len(always_ssl_sleeps) == 2

    # HTTPError subclasses URLError, so 400/401/403/404/410 MUST NOT be retried
    for code in (400, 401, 403, 404, 410):
        http_attempts = {"count": 0}
        http_sleeps: list[float] = []

        def _non_retryable(status_code: int = code, counter: dict[str, int] = http_attempts) -> None:
            counter["count"] += 1
            raise urllib.error.HTTPError(
                "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                status_code,
                "client error",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )

        with pytest.raises(urllib.error.HTTPError):
            call_with_backoff(
                _non_retryable,
                max_attempts=4,
                sleep_fn=http_sleeps.append,
            )
        assert http_attempts["count"] == 1
        assert http_sleeps == []

    # HTTPError 503 IS retried
    retry_http_attempts = {"count": 0}
    retry_http_sleeps: list[float] = []

    def _retryable_503() -> str:
        retry_http_attempts["count"] += 1
        if retry_http_attempts["count"] == 1:
            raise urllib.error.HTTPError(
                "https://www.googleapis.com/calendar/v3/calendars/primary/events",
                503,
                "service unavailable",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )
        return "ok-503"

    assert (
        call_with_backoff(
            _retryable_503,
            max_attempts=3,
            base_seconds=0.2,
            sleep_fn=retry_http_sleeps.append,
            rng=lambda _a, _b: 0.0,
        )
        == "ok-503"
    )
    assert retry_http_attempts["count"] == 2
    assert retry_http_sleeps == [0.2]


def test_calendar_watcher_multicalendar_sync_cursors_url_encoding_and_legacy_mocks(
    tmp_path: Path,
) -> None:
    family_cal = "family-cal@group.calendar.google.com"
    work_cal = "work-cal@example.com"
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        calendar_ids=["primary", family_cal, work_cal],
        context_calendar_ids=[work_cal],
        enable_prep_triggers=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)

    now_ts = 1795490000.0
    phase = {"step": "watermark"}
    seen_urls: list[str] = []

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        seen_urls.append(url)
        assert params.get("timeMin") is None
        if url == f"{CALENDAR_API_BASE}/calendars/primary/events":
            if phase["step"] == "watermark":
                return {"nextSyncToken": "sync-p-1", "items": []}
            assert params.get("syncToken") == "sync-p-1"
            return {
                "nextSyncToken": "sync-p-2",
                "items": [
                    {
                        "id": "ev-primary-1",
                        "status": "confirmed",
                        "summary": "Dentist",
                        "updated": "2026-11-23T18:00:00Z",
                        "organizer": {"email": "owner@example.com"},
                        "start": {"dateTime": "2026-11-25T10:00:00-08:00"},
                        "end": {"dateTime": "2026-11-25T11:00:00-08:00"},
                    }
                ],
            }
        if url == f"{CALENDAR_API_BASE}/calendars/family-cal%40group.calendar.google.com/events":
            if phase["step"] == "watermark":
                return {"nextSyncToken": "sync-f-1", "items": []}
            assert params.get("syncToken") == "sync-f-1"
            return {
                "nextSyncToken": "sync-f-2",
                "items": [
                    {
                        "id": "ev-family-1",
                        "status": "confirmed",
                        "summary": "Soccer Practice",
                        "updated": "2026-11-23T18:05:00Z",
                        "organizer": {"email": "partner@example.com"},
                        "location": "North Field",
                        "start": {"dateTime": "2026-11-25T16:00:00-08:00"},
                        "end": {"dateTime": "2026-11-25T17:00:00-08:00"},
                    }
                ],
            }
        if url == f"{CALENDAR_API_BASE}/calendars/work-cal%40example.com/events":
            if phase["step"] == "watermark":
                return {"nextSyncToken": "sync-w-1", "items": []}
            assert params.get("syncToken") == "sync-w-1"
            return {
                "nextSyncToken": "sync-w-2",
                "items": [
                    {
                        "id": "ev-work-1",
                        "status": "confirmed",
                        "summary": "Arch Sync",
                        "updated": "2026-11-23T18:10:00Z",
                        "organizer": {"email": "work-cal@example.com"},
                        "start": {"dateTime": "2026-11-25T13:00:00-08:00"},
                        "end": {"dateTime": "2026-11-25T14:00:00-08:00"},
                    }
                ],
            }
        raise AssertionError(f"Unexpected URL: {url}")

    watcher = CalendarWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        now_fn=lambda: now_ts,
        sleep_fn=lambda _: None,
    )

    res_start = watcher.poll_once()
    assert res_start["status"] == "watermarked"
    assert res_start["sync_token"] == "sync-p-1"
    loaded_cursors = cursors.load()
    assert loaded_cursors["calendar_sync_token"] == "sync-p-1"
    assert loaded_cursors[f"calendar_sync_token:{family_cal}"] == "sync-f-1"
    assert loaded_cursors[f"calendar_sync_token:{work_cal}"] == "sync-w-1"
    assert queue.get_queue_stats()["total"] == 0

    phase["step"] = "incremental"
    res_inc = watcher.poll_once()
    assert res_inc["status"] == "ok"
    assert res_inc["sync_token"] == "sync-p-2"
    assert res_inc["enqueued"] == 3
    loaded_after = cursors.load()
    assert loaded_after["calendar_sync_token"] == "sync-p-2"
    assert loaded_after[f"calendar_sync_token:{family_cal}"] == "sync-f-2"
    assert loaded_after[f"calendar_sync_token:{work_cal}"] == "sync-w-2"

    claimed: dict[str, dict[str, Any]] = {}
    while (ev := queue.claim_next_event(now=now_ts + 10)) is not None:
        claimed[ev["key"]] = ev
    assert set(claimed.keys()) == {"ev-primary-1", "ev-family-1", "ev-work-1"}

    assert "Calendar:" not in claimed["ev-primary-1"]["body"]
    assert claimed["ev-primary-1"]["external_id"] == "ev-primary-1:2026-11-23T18:00:00Z"

    assert f"Calendar: {family_cal}" in claimed["ev-family-1"]["body"]
    assert claimed["ev-family-1"]["external_id"] == f"{family_cal}:ev-family-1:2026-11-23T18:05:00Z"

    assert f"Calendar: {work_cal}" in claimed["ev-work-1"]["body"]

    # Legacy single-calendar mock implementing list_events(sync_token=..., page_token=...)
    # without calendar_id / time_min / time_max / single_events kwargs must not raise TypeError.
    class LegacyListEventsClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str | None, str | None]] = []

        def list_events(
            self,
            *,
            sync_token: str | None = None,
            page_token: str | None = None,
        ) -> dict[str, Any]:
            self.calls.append((sync_token, page_token))
            if sync_token is None:
                return {"nextSyncToken": "legacy-sync-1", "items": []}
            return {"nextSyncToken": "legacy-sync-2", "items": []}

    legacy_cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        enable_prep_triggers=True,
        state_dir=tmp_path / "legacy_state",
        memory_dir=tmp_path / "legacy_mem",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    legacy_q = BriefQueue(legacy_cfg.db_path, allowlisted_senders=legacy_cfg.allowlisted_emails)
    legacy_q.init_db()
    legacy_cursors = CursorStore(legacy_cfg.cursors_path)
    legacy_client = LegacyListEventsClient()
    legacy_watcher = CalendarWatcher(
        legacy_q,
        legacy_cursors,
        legacy_cfg,
        api_client=legacy_client,
        now_fn=lambda: now_ts,
        sleep_fn=lambda _: None,
    )
    assert legacy_watcher.poll_once()["status"] == "watermarked"
    assert legacy_watcher.poll_once()["status"] == "ok"
    assert len(legacy_client.calls) == 3  # watermark + incremental sync + prep scan


def test_calendar_watcher_prep_triggers_window_filtering_dedupe_reschedule_and_pruning(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    family_cal = "family-cal@group.calendar.google.com"
    work_cal = "work-cal@example.com"
    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        calendar_ids=["primary", family_cal, work_cal],
        context_calendar_ids=[work_cal],
        prep_lead_min_minutes=45,
        prep_lead_max_minutes=60,
        enable_prep_triggers=True,
        dry_run=True,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)

    # Pre-seed sync tokens + one stale (>48h) prep entry to verify pruning
    base_now = 1795490000.0
    cursors.save(
        {
            "calendar_sync_token": "sync-p-1",
            f"calendar_sync_token:{family_cal}": "sync-f-1",
            f"calendar_sync_token:{work_cal}": "sync-w-1",
            "calendar_prep_notified": {
                "old-ev|2026-11-20T10:00:00Z": base_now - (49.0 * 3600.0),
            },
        }
    )

    now_holder = {"ts": base_now}

    def _iso_offset(minutes: int, base: float | None = None) -> str:
        ref = now_holder["ts"] if base is None else base
        dt = datetime.fromtimestamp(ref, tz=UTC) + timedelta(minutes=minutes)
        return dt.isoformat().replace("+00:00", "Z")

    primary_start_50 = _iso_offset(50)
    family_start_55 = _iso_offset(55)
    rescheduled_start_52 = _iso_offset(52, base=base_now + 600.0)
    prep_mode = {"step": "initial"}

    class MultiCalendarClient:
        def __init__(self) -> None:
            self.prep_calls: list[tuple[str, dict[str, Any]]] = []

        def list_events(
            self,
            *,
            calendar_id: str = "primary",
            sync_token: str | None = None,
            page_token: str | None = None,
            time_min: str | None = None,
            time_max: str | None = None,
            single_events: bool | None = None,
        ) -> dict[str, Any]:
            if sync_token is not None:
                return {"nextSyncToken": sync_token, "items": []}

            self.prep_calls.append(
                (
                    calendar_id,
                    {
                        "time_min": time_min,
                        "time_max": time_max,
                        "single_events": single_events,
                    },
                )
            )
            assert single_events is True
            assert calendar_id != work_cal  # context_calendar_ids must be skipped

            if calendar_id == "primary":
                if prep_mode["step"] == "initial":
                    return {
                        "items": [
                            {
                                "id": "ev-prep-loc",
                                "status": "confirmed",
                                "summary": "Pediatrician Visit",
                                "location": "123 Clinic Way",
                                "organizer": {"email": "owner@example.com"},
                                "start": {"dateTime": primary_start_50},
                                "end": {"dateTime": _iso_offset(110)},
                            },
                            {
                                "id": "ev-no-context",
                                "status": "confirmed",
                                "summary": "Solo Focus Block",
                                "attendees": [{"email": "owner@example.com", "self": True}],
                                "start": {"dateTime": _iso_offset(50)},
                                "end": {"dateTime": _iso_offset(80)},
                            },
                            {
                                "id": "ev-all-day",
                                "status": "confirmed",
                                "summary": "School Holiday",
                                "location": "Home",
                                "start": {"date": "2026-11-24"},
                                "end": {"date": "2026-11-25"},
                            },
                            {
                                "id": "ev-cancelled",
                                "status": "cancelled",
                                "summary": "Cancelled Call",
                                "location": "Room 2",
                                "start": {"dateTime": _iso_offset(50)},
                                "end": {"dateTime": _iso_offset(80)},
                            },
                            {
                                "id": "ev-tentative",
                                "status": "tentative",
                                "summary": "Maybe Coffee",
                                "location": "Cafe",
                                "start": {"dateTime": _iso_offset(50)},
                                "end": {"dateTime": _iso_offset(80)},
                            },
                            {
                                "id": "ev-too-soon",
                                "status": "confirmed",
                                "summary": "Too Soon",
                                "location": "Office",
                                "start": {"dateTime": _iso_offset(30)},
                                "end": {"dateTime": _iso_offset(60)},
                            },
                            {
                                "id": "ev-too-far",
                                "status": "confirmed",
                                "summary": "Too Far",
                                "location": "Office",
                                "start": {"dateTime": _iso_offset(75)},
                                "end": {"dateTime": _iso_offset(105)},
                            },
                        ]
                    }
                # Rescheduled ev-prep-loc to a new start time inside [45, 60]
                return {
                    "items": [
                        {
                            "id": "ev-prep-loc",
                            "status": "confirmed",
                            "summary": "Pediatrician Visit",
                            "location": "123 Clinic Way",
                            "organizer": {"email": "owner@example.com"},
                            "start": {"dateTime": rescheduled_start_52},
                            "end": {"dateTime": _iso_offset(112, base=base_now + 600.0)},
                        }
                    ]
                }

            if calendar_id == family_cal:
                if prep_mode["step"] == "initial":
                    return {
                        "items": [
                            {
                                "id": "ev-family-zoom",
                                "status": "confirmed",
                                "summary": "Parent Teacher Conference",
                                "hangoutLink": "https://meet.example.com/ptc",
                                "organizer": {"email": "teacher@school.example.org"},
                                "start": {"dateTime": family_start_55},
                                "end": {"dateTime": _iso_offset(85)},
                            }
                        ]
                    }
                return {"items": []}

            raise AssertionError(f"Unexpected calendar_id: {calendar_id}")

    client = MultiCalendarClient()
    watcher = CalendarWatcher(
        queue,
        cursors,
        cfg,
        api_client=client,
        now_fn=lambda: now_holder["ts"],
        sleep_fn=lambda _: None,
    )

    # 1. Initial poll triggers 2 valid prep events, skips no-context/all-day/cancelled/tentative/out-of-window/context-cal
    res1 = watcher.poll_once()
    assert res1["status"] == "ok"
    assert res1["prep_enqueued"] == 2
    assert res1["enqueued"] == 2
    assert [cal for cal, _ in client.prep_calls] == ["primary", family_cal]

    ev_a = queue.claim_next_event(now=base_now + 1)
    ev_b = queue.claim_next_event(now=base_now + 1)
    ev_none = queue.claim_next_event(now=base_now + 1)
    assert ev_a is not None and ev_b is not None and ev_none is None

    by_ext = {ev_a["external_id"]: ev_a, ev_b["external_id"]: ev_b}
    assert f"prep:ev-prep-loc:{primary_start_50}" in by_ext
    assert f"prep:ev-family-zoom:{family_start_55}" in by_ext

    p_ev = by_ext[f"prep:ev-prep-loc:{primary_start_50}"]
    assert p_ev["source"] == "calendar"
    assert "[PREP REMINDER: starts in 50m]" in p_ev["body"]
    assert "Location: 123 Clinic Way" in p_ev["body"]
    assert "Calendar:" not in p_ev["body"]

    f_ev = by_ext[f"prep:ev-family-zoom:{family_start_55}"]
    assert f"Calendar: {family_cal}" in f_ev["body"]
    assert "Meeting Link: https://meet.example.com/ptc" in f_ev["body"]

    # Stale >48h entry was pruned from calendar_prep_notified
    notified_map = cursors.load()["calendar_prep_notified"]
    assert "old-ev|2026-11-20T10:00:00Z" not in notified_map
    assert len(notified_map) == 2

    # 2. Polling again with identical (event_id, start_time) dedupes cleanly
    res2 = watcher.poll_once()
    assert res2["prep_enqueued"] == 0
    assert res2["enqueued"] == 0
    assert queue.claim_next_event(now=base_now + 2) is None

    # 3. Rescheduling ev-prep-loc to a new start time re-alerts once
    now_holder["ts"] = base_now + 600.0
    prep_mode["step"] = "rescheduled"
    res3 = watcher.poll_once()
    assert res3["prep_enqueued"] == 1
    assert res3["enqueued"] == 1
    ev_resched = queue.claim_next_event(now=now_holder["ts"] + 1)
    assert ev_resched is not None
    assert ev_resched["external_id"] == f"prep:ev-prep-loc:{rescheduled_start_52}"

    # 4. Disabling enable_prep_triggers skips prep queries altogether
    client.prep_calls.clear()
    cfg_disabled = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        calendar_ids=["primary"],
        enable_prep_triggers=False,
        state_dir=cfg.state_dir,
        memory_dir=cfg.memory_dir,
        prompts_dir=cfg.prompts_dir,
    )
    watcher_disabled = CalendarWatcher(
        queue,
        cursors,
        cfg_disabled,
        api_client=client,
        now_fn=lambda: now_holder["ts"],
        sleep_fn=lambda _: None,
    )
    res4 = watcher_disabled.poll_once()
    assert res4["prep_enqueued"] == 0
    assert client.prep_calls == []


def test_extract_gmail_body_text_strips_zero_width_preheaders_and_respects_max_chars() -> None:
    preheader_html = (
        "<div>"
        + ("&zwnj;&nbsp;\u200c\u200b\u200d\ufeff" * 1200)
        + "</div>"
        + "<p>Cloud Chronicle Weekly Events: Science Fair Friday at 6:00 PM PT.</p>"
    )
    html_payload = {
        "mimeType": "text/html",
        "body": {"data": _b64(preheader_html)},
    }
    extracted = _extract_gmail_body_text(html_payload)
    assert extracted.startswith("Cloud Chronicle Weekly Events: Science Fair Friday at 6:00 PM PT.")
    for zw in ("\u200c", "\u200b", "\u200d", "\ufeff"):
        assert zw not in extracted

    # Plain-text part containing only invisible chars + whitespace falls back to HTML part
    multipart_payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": _b64("\u200c \u200b \u200d \ufeff \n")}},
            {"mimeType": "text/html", "body": {"data": _b64("<p>Real newsletter body</p>")}},
        ],
    }
    assert _extract_gmail_body_text(multipart_payload) == "Real newsletter body"

    # Default max_chars=4000 vs explicit max_chars=12000
    long_plain = ("\u200c\u200b" * 500) + ("A" * 9000)
    plain_payload = {"mimeType": "text/plain", "body": {"data": _b64(long_plain)}}
    default_out = _extract_gmail_body_text(plain_payload)
    assert len(default_out) == 4000
    assert default_out.endswith("...")

    expanded_out = _extract_gmail_body_text(plain_payload, max_chars=12000)
    assert len(expanded_out) == 9000
    assert expanded_out == "A" * 9000

    too_long_plain = {"mimeType": "text/plain", "body": {"data": _b64("B" * 13000)}}
    capped_expanded = _extract_gmail_body_text(too_long_plain, max_chars=12000)
    assert len(capped_expanded) == 12000
    assert capped_expanded.endswith("...")


def test_gmail_watcher_raises_max_chars_for_always_summarize_newsletters(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()
    cursors = CursorStore(cfg.cursors_path)
    cursors.save({"gmail_history_id": "100"})

    cloud_body = ("&zwnj;\u200b\u200c\u200d\ufeff" * 1500) + ("<p>" + ("C" * 8000) + " END_CLOUD</p>")
    principal_body = ("\u200c" * 3000) + ("P" * 8000) + " END_PRINCIPAL"
    regular_body = "R" * 6000

    messages: dict[str, dict[str, Any]] = {
        "m-cloud": {
            "id": "m-cloud",
            "threadId": "t-cloud",
            "labelIds": ["INBOX"],
            "internalDate": "1795490100000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "School News <news@school-mailer.example>"},
                    {"name": "Subject", "value": "Roy Cloud Chronicle - Week 14"},
                    {"name": "List-Unsubscribe", "value": "<mailto:unsub@school-mailer.example>"},
                ],
                "mimeType": "text/html",
                "body": {"data": _b64(cloud_body)},
            },
        },
        "m-principal": {
            "id": "m-principal",
            "threadId": "t-principal",
            "labelIds": ["INBOX"],
            "internalDate": "1795490101000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Principal <mbowdoin@rcsdk8.net>"},
                    {"name": "Subject", "value": "Friday School Update"},
                    {"name": "List-Unsubscribe", "value": "<mailto:unsub@rcsdk8.net>"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64(principal_body)},
            },
        },
        "m-regular": {
            "id": "m-regular",
            "threadId": "t-regular",
            "labelIds": ["INBOX"],
            "internalDate": "1795490102000",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Friend <friend@example.org>"},
                    {"name": "Subject", "value": "Long Personal Letter"},
                ],
                "mimeType": "text/plain",
                "body": {"data": _b64(regular_body)},
            },
        },
    }

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        if url.endswith("/users/me/history"):
            return {
                "historyId": "110",
                "history": [
                    {
                        "messagesAdded": [
                            {"message": {"id": "m-cloud"}},
                            {"message": {"id": "m-principal"}},
                            {"message": {"id": "m-regular"}},
                        ]
                    }
                ],
            }
        if "/users/me/messages/" in url:
            return messages[url.rsplit("/", 1)[-1]]
        raise AssertionError(f"Unexpected URL: {url}")

    watcher = GmailWatcher(
        queue,
        cursors,
        cfg,
        api_client=FakeApiClient(_handler),
        now_fn=lambda: 1795490200.0,
        sleep_fn=lambda _: None,
    )
    res = watcher.poll_once()
    assert res["enqueued"] == 3

    events: dict[str, dict[str, Any]] = {}
    while (ev := queue.claim_next_event(now=1795490300.0)) is not None:
        events[ev["external_id"]] = ev

    assert "END_CLOUD" in events["m-cloud"]["body"]
    assert "\u200c" not in events["m-cloud"]["body"]
    assert "END_PRINCIPAL" in events["m-principal"]["body"]
    assert "\u200c" not in events["m-principal"]["body"]

    regular_tail = events["m-regular"]["body"].split("\n\n", 1)[-1]
    assert len(regular_tail) == 4000
    assert regular_tail.endswith("...")


def test_fetch_inbox_archive_candidates_enqueue_sweep_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from tools.brief import timer_runner
    from tools.brief.timer_runner import (
        enqueue_morning_inbox_sweep,
        fetch_inbox_archive_candidates,
    )

    cfg = BriefConfig(
        allowlisted_emails=["owner@example.com"],
        vip_senders=["vip@example.org"],
        readonly_token_path=tmp_path / "missing_ro.json",
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        prompts_dir=REPO_ROOT / "prompts" / "brief",
    )
    queue = BriefQueue(cfg.db_path, allowlisted_senders=cfg.allowlisted_emails)
    queue.init_db()

    # Gracefully returns None when no credentials or client are available
    assert fetch_inbox_archive_candidates(1795490000.0, "America/Los_Angeles", config=cfg) is None
    assert enqueue_morning_inbox_sweep(queue, now=1795490000.0, config=cfg) is None

    seen_queries: list[str] = []
    messages: dict[str, dict[str, Any]] = {
        "m-vip-1": {
            "id": "m-vip-1",
            "threadId": "t-vip",
            "labelIds": ["INBOX"],
            "internalDate": "1795480000000",
            "snippet": "Quick check-in",
            "payload": {
                "headers": [
                    {"name": "From", "value": "VIP Person <vip@example.org>"},
                    {"name": "Subject", "value": "Weekend Plans"},
                ]
            },
        },
        "m-vip-older": {
            "id": "m-vip-older",
            "threadId": "t-vip",
            "labelIds": ["INBOX", "UNREAD"],
            "internalDate": "1795470000000",
            "snippet": "Earlier note",
            "payload": {
                "headers": [
                    {"name": "From", "value": "VIP Person <vip@example.org>"},
                    {"name": "Subject", "value": "Weekend Plans"},
                ]
            },
        },
        "m-owner": {
            "id": "m-owner",
            "threadId": "t-owner",
            "labelIds": ["INBOX", "UNREAD"],
            "internalDate": "1795485000000",
            "snippet": "Note to self",
            "payload": {
                "headers": [
                    {"name": "From", "value": "Owner <owner@example.com>"},
                    {"name": "Subject", "value": "Grocery List"},
                ]
            },
        },
        "m-sent": {
            "id": "m-sent",
            "threadId": "t-sent",
            "labelIds": ["INBOX", "SENT"],
            "payload": {"headers": [{"name": "From", "value": "owner@example.com"}]},
        },
        "m-draft": {
            "id": "m-draft",
            "threadId": "t-draft",
            "labelIds": ["DRAFT"],
            "payload": {"headers": [{"name": "From", "value": "owner@example.com"}]},
        },
        "m-trash": {
            "id": "m-trash",
            "threadId": "t-trash",
            "labelIds": ["TRASH"],
            "payload": {"headers": [{"name": "From", "value": "a@example.com"}]},
        },
        "m-spam": {
            "id": "m-spam",
            "threadId": "t-spam",
            "labelIds": ["SPAM"],
            "payload": {"headers": [{"name": "From", "value": "b@example.com"}]},
        },
    }

    def _handler(url: str, params: dict[str, Any]) -> dict[str, Any]:
        if url == f"{GMAIL_API_BASE}/users/me/messages":
            seen_queries.append(str(params.get("q") or ""))
            assert params.get("maxResults") == 30
            return {"messages": [{"id": mid} for mid in messages]}
        if url.startswith(f"{GMAIL_API_BASE}/users/me/messages/"):
            return messages[url.rsplit("/", 1)[-1]]
        raise AssertionError(f"Unexpected URL: {url}")

    fake_client = FakeApiClient(_handler)
    scan = fetch_inbox_archive_candidates(
        1795490000.0,
        "America/Los_Angeles",
        lookback_days=7,
        max_messages=30,
        config=cfg,
        gmail_client=fake_client,
    )
    assert scan is not None
    assert seen_queries == ["in:inbox -is:starred newer_than:7d"]
    assert scan["query"] == "in:inbox -is:starred newer_than:7d"
    assert scan["scanned_count"] == 7
    assert scan["candidate_count"] == 2

    by_tid = {c["thread_id"]: c for c in scan["candidates"]}
    assert set(by_tid.keys()) == {"t-vip", "t-owner"}

    vip_cand = by_tid["t-vip"]
    assert set(vip_cand.keys()) == {
        "thread_id",
        "message_id",
        "sender",
        "sender_email",
        "subject",
        "date_pt",
        "is_unread",
        "labels",
        "snippet",
        "is_vip",
        "is_allowlisted",
    }
    assert vip_cand["message_id"] == "m-vip-1"
    assert vip_cand["sender"] == "VIP Person"
    assert vip_cand["sender_email"] == "vip@example.org"
    assert vip_cand["subject"] == "Weekend Plans"
    assert vip_cand["date_pt"].endswith(" PT")
    assert vip_cand["is_unread"] is True  # merged from m-vip-older on same thread
    assert vip_cand["labels"] == ["INBOX"]
    assert vip_cand["snippet"] == "Quick check-in"
    assert vip_cand["is_vip"] is True
    assert vip_cand["is_allowlisted"] is False

    owner_cand = by_tid["t-owner"]
    assert owner_cand["is_vip"] is False
    assert owner_cand["is_allowlisted"] is True
    assert owner_cand["is_unread"] is True

    # Enqueue morning inbox sweep idempotently
    pt = ZoneInfo("America/Los_Angeles")
    sweep_dt = datetime(2026, 11, 23, 7, 15, tzinfo=pt)
    ev_id = enqueue_morning_inbox_sweep(
        queue,
        now=sweep_dt,
        tz_name="America/Los_Angeles",
        config=cfg,
        gmail_client=fake_client,
    )
    assert ev_id is not None
    assert (
        enqueue_morning_inbox_sweep(
            queue,
            now=sweep_dt,
            tz_name="America/Los_Angeles",
            config=cfg,
            gmail_client=fake_client,
        )
        is None
    )

    ev = queue.claim_next_event(now=sweep_dt.timestamp() + 10.0)
    assert ev is not None
    assert ev["source"] == "timer"
    assert ev["key"] == "morning-inbox-sweep"
    assert ev["target_tag"] == "timer/morning-inbox-sweep"
    assert ev["external_id"] == "morning-inbox-sweep-2026-11-23"
    body = json.loads(ev["body"])
    assert body["type"] == "morning_inbox_sweep"
    assert body["candidate_count"] == 2
    assert len(body["candidates"]) == 2

    # Empty scan skips when skip_if_empty=True, enqueues when skip_if_empty=False
    empty_client = FakeApiClient(lambda _u, _p: {"messages": []})
    next_dt = datetime(2026, 11, 24, 7, 15, tzinfo=pt)
    assert (
        enqueue_morning_inbox_sweep(
            queue,
            now=next_dt,
            config=cfg,
            gmail_client=empty_client,
            skip_if_empty=True,
        )
        is None
    )
    ev_empty_id = enqueue_morning_inbox_sweep(
        queue,
        now=next_dt,
        config=cfg,
        gmail_client=empty_client,
        skip_if_empty=False,
    )
    assert ev_empty_id is not None

    # CLI 'morning-inbox-sweep' subcommand wiring
    monkeypatch.setattr(
        timer_runner,
        "fetch_inbox_archive_candidates",
        lambda *_a, **_kw: {
            "query": "in:inbox -is:starred newer_than:7d",
            "lookback_days": 7,
            "scanned_count": 1,
            "candidate_count": 1,
            "candidates": [owner_cand],
        },
    )
    cli_state = tmp_path / "cli_state"
    cli_mem = tmp_path / "cli_mem"
    assert (
        timer_runner.main(
            ["--state-dir", str(cli_state), "--memory-dir", str(cli_mem), "morning-inbox-sweep"]
        )
        == 0
    )
    cli_q = BriefQueue(cli_state / "inbox.db")
    cli_ev = cli_q.claim_next_event(now=9999999999.0)
    assert cli_ev is not None
    assert cli_ev["target_tag"] == "timer/morning-inbox-sweep"
