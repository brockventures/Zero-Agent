"""Unit tests for BRIEF gate config, write action validation, split OAuth, and Calendar/Gmail draft execution."""

from __future__ import annotations

import base64
import email
import email.policy
import io
import json
import logging
import sys
import tomllib
import urllib.error
import urllib.parse
from pathlib import Path
from types import MappingProxyType
from typing import Any, Self

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.actions import (
    ALLOWED_GATE_ACTIONS,
    CALENDAR_WRITE_SCOPE,
    GMAIL_API_BASE,
    GMAIL_COMPOSE_SCOPE,
    GMAIL_MODIFY_SCOPE,
    READONLY_OAUTH_SCOPES,
    WRITE_OAUTH_SCOPES,
    GoogleCalendarWriteClient,
    GoogleGmailDraftWriteClient,
    LocalTasksWriteClient,
    build_oauth_consent_urls,
    canonical_proposal_hash,
    exchange_oauth_authorization_code,
    execute_action,
    resolve_gate_write_credentials,
    validate_action_args,
)
from tools.brief.config import DEFAULT_GATE_WRITE_TOKEN_PATH, BriefConfig


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _write_oauth_file(path: Path, *, mode: int = 0o600, client_id: str = "cid-123") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "client_id": client_id,
                "client_secret": "super-secret-value-do-not-leak",
                "refresh_token": "refresh-secret-do-not-leak",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def test_gate_config_defaults_toml_example_and_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    example_parsed = tomllib.loads((REPO_ROOT / "config" / "brief.toml.example").read_text(encoding="utf-8"))
    gate_sec = example_parsed["gate"]
    assert gate_sec["write_token_path"] == "/secrets/brief_write_token.json"
    assert gate_sec["allow_shared_oauth_fallback"] is False
    assert gate_sec["max_proposal_ttl_seconds"] == 604800
    assert gate_sec["default_calendar_id"] == "primary"

    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    cfg_default = BriefConfig(state_dir=state_dir, memory_dir=memory_dir)
    assert cfg_default.gate_write_token_path == DEFAULT_GATE_WRITE_TOKEN_PATH
    assert cfg_default.gate_allow_shared_oauth_fallback is False
    assert cfg_default.gate_max_proposal_ttl_seconds == 604800
    assert cfg_default.gate_default_calendar_id == "primary"
    assert cfg_default.gate_db_path == state_dir / "gate.db"

    # Unprefixed [gate] keys
    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        '[gate]\n'
        'write_token_path = "/tmp/custom_write.json"\n'
        'allow_shared_oauth_fallback = true\n'
        'max_proposal_ttl_seconds = 3600\n'
        'default_calendar_id = "team@example.com"\n',
        encoding="utf-8",
    )
    cfg_loaded = BriefConfig.load(
        config_path=toml_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=tmp_path / "none.json",
    )
    assert cfg_loaded.gate_write_token_path == Path("/tmp/custom_write.json")
    assert cfg_loaded.gate_allow_shared_oauth_fallback is True
    assert cfg_loaded.gate_max_proposal_ttl_seconds == 3600
    assert cfg_loaded.gate_default_calendar_id == "team@example.com"
    assert cfg_loaded.gate_db_path == state_dir / "gate.db"

    # Prefixed gate_* alias fallback
    alias_toml = tmp_path / "alias.toml"
    alias_toml.write_text(
        '[gate]\n'
        'gate_write_token_path = "/tmp/alias_write.json"\n'
        'gate_allow_shared_oauth_fallback = true\n'
        'gate_max_proposal_ttl_seconds = 7200\n'
        'gate_default_calendar_id = "family@example.org"\n',
        encoding="utf-8",
    )
    cfg_alias = BriefConfig.load(
        config_path=alias_toml,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=tmp_path / "none.json",
    )
    assert cfg_alias.gate_write_token_path == Path("/tmp/alias_write.json")
    assert cfg_alias.gate_allow_shared_oauth_fallback is True
    assert cfg_alias.gate_max_proposal_ttl_seconds == 7200
    assert cfg_alias.gate_default_calendar_id == "family@example.org"


def test_allowlist_and_canonical_proposal_hash_stability() -> None:
    assert ALLOWED_GATE_ACTIONS == frozenset(
        {
            "calendar.create",
            "calendar.update",
            "gmail.create_draft",
            "gmail.archive_thread",
            "gmail.archive_threads",
            "tasks.reschedule",
            "tasks.reschedule_batch",
        }
    )

    for blocked in ("gmail.send", "gmail.delete", "calendar.delete", "shell.exec", ""):
        with pytest.raises(ValueError):
            validate_action_args(blocked, {"summary": "Nope"})
        with pytest.raises(ValueError):
            execute_action(blocked, {"summary": "Nope"}, BriefConfig(dry_run=True))

    args_a = {
        "summary": "Soccer Practice",
        "start": "2026-11-24T16:00:00-08:00",
        "end": "2026-11-24T17:30:00-08:00",
        "attendees": ["coach@example.org", "owner@example.com"],
        "location": "North Field",
    }
    args_b = MappingProxyType(
        {
            "location": "North Field",
            "attendees": ["coach@example.org", "owner@example.com"],
            "end": "2026-11-24T17:30:00-08:00",
            "start": "2026-11-24T16:00:00-08:00",
            "summary": "Soccer Practice",
        }
    )
    hash_a = canonical_proposal_hash("calendar.create", args_a)
    hash_b = canonical_proposal_hash("calendar.create", args_b)
    assert len(hash_a) == 64
    assert hash_a == hash_b
    assert hash_a != canonical_proposal_hash(
        "calendar.create",
        {**args_a, "summary": "Tampered Practice"},
    )


def test_validate_action_args_create_and_update_schemas() -> None:
    # Naive timestamps localized to America/Los_Angeles (-08:00 in Nov)
    created = validate_action_args(
        "calendar.create",
        {
            "summary": "  Dentist Visit  ",
            "start": "2026-11-24T09:00:00",
            "end": "2026-11-24T10:00:00",
            "attendees": ["Owner <owner@example.com>", "coach@example.org", "OWNER@example.com"],
            "location": "  Main St Clinic ",
            "description": "Routine checkup",
        },
    )
    assert created == {
        "calendar_id": "primary",
        "summary": "Dentist Visit",
        "start": "2026-11-24T09:00:00-08:00",
        "end": "2026-11-24T10:00:00-08:00",
        "location": "Main St Clinic",
        "description": "Routine checkup",
        "attendees": ["owner@example.com", "coach@example.org"],
    }

    # Unknown/extra fields strictly rejected
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "calendar.create",
            {
                "summary": "Meet",
                "start": "2026-11-24T09:00:00",
                "end": "2026-11-24T10:00:00",
                "sendUpdates": "all",
            },
        )

    # end <= start rejected
    with pytest.raises(ValueError, match="strictly after"):
        validate_action_args(
            "calendar.create",
            {
                "summary": "Meet",
                "start": "2026-11-24T10:00:00",
                "end": "2026-11-24T10:00:00",
            },
        )

    # Invalid attendees rejected (string instead of list, invalid email)
    with pytest.raises(TypeError, match="attendees"):
        validate_action_args(
            "calendar.create",
            {
                "summary": "Meet",
                "start": "2026-11-24T09:00:00",
                "end": "2026-11-24T10:00:00",
                "attendees": "owner@example.com",
            },
        )
    with pytest.raises(ValueError, match="not a valid email"):
        validate_action_args(
            "calendar.create",
            {
                "summary": "Meet",
                "start": "2026-11-24T09:00:00",
                "end": "2026-11-24T10:00:00",
                "attendees": ["not-an-email"],
            },
        )

    # Update requires event_id + at least one mutable field
    with pytest.raises(ValueError, match="event_id"):
        validate_action_args("calendar.update", {"summary": "New"})
    with pytest.raises(ValueError, match="at least one mutable field"):
        validate_action_args("calendar.update", {"event_id": "evt-1"})
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args("calendar.update", {"event_id": "evt-1", "summary": "New", "extra": 1})
    with pytest.raises(ValueError, match="strictly after"):
        validate_action_args(
            "calendar.update",
            {
                "event_id": "evt-1",
                "start": "2026-11-24T12:00:00-08:00",
                "end": "2026-11-24T11:00:00-08:00",
            },
        )

    updated = validate_action_args(
        "calendar.update",
        {"event_id": " evt-99 ", "location": "Field B", "calendar_id": "work@example.com"},
    )
    assert updated == {
        "calendar_id": "work@example.com",
        "event_id": "evt-99",
        "location": "Field B",
    }


def test_validate_action_args_gmail_create_draft_and_crlf_injection() -> None:
    # Single recipient string normalized to lowercase list
    draft_single = validate_action_args(
        "gmail.create_draft",
        {
            "to": "Coach Bob <Coach@Example.org>",
            "subject": "  Saturday Practice Update  ",
            "body": "Hi Coach,\n\nWe will arrive 15 minutes early.\n",
        },
    )
    assert draft_single == {
        "to": ["coach@example.org"],
        "subject": "Saturday Practice Update",
        "body": "Hi Coach,\n\nWe will arrive 15 minutes early.",
    }

    # Multi-recipient deduplication + threading metadata
    draft_full = validate_action_args(
        "gmail.create_draft",
        {
            "to": ["Owner <owner@example.com>", "coach@example.org", "OWNER@example.com"],
            "cc": ["Assistant <asst@example.org>", "ASST@example.org"],
            "bcc": "archive@example.com",
            "subject": "Re: Game Schedule",
            "body": "Confirmed for 10:00 AM PT.",
            "thread_id": "18f123abc_XYZ-9",
            "in_reply_to": " <msg-123@mail.example.com> ",
            "references": " <msg-100@mail.example.com> <msg-123@mail.example.com> ",
        },
    )
    assert draft_full == {
        "to": ["owner@example.com", "coach@example.org"],
        "cc": ["asst@example.org"],
        "bcc": ["archive@example.com"],
        "subject": "Re: Game Schedule",
        "body": "Confirmed for 10:00 AM PT.",
        "thread_id": "18f123abc_XYZ-9",
        "in_reply_to": "<msg-123@mail.example.com>",
        "references": "<msg-100@mail.example.com> <msg-123@mail.example.com>",
    }

    # Missing required arguments
    for missing_field in ("to", "subject", "body"):
        base = {"to": ["a@example.com"], "subject": "Hi", "body": "Hello"}
        base.pop(missing_field)
        with pytest.raises(ValueError, match="Missing required argument"):
            validate_action_args("gmail.create_draft", base)

    # Unsupported extra arguments rejected
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "send_now": True},
        )

    # CRLF header injection strictly rejected across all header fields
    crlf_cases = [
        {"to": "a@example.com\r\nBcc: evil@example.org", "subject": "Hi", "body": "Hello"},
        {"to": ["a@example.com\nX-Evil: 1"], "subject": "Hi", "body": "Hello"},
        {"to": "a@example.com", "cc": "b@example.com\r\nBcc: evil@example.org", "subject": "Hi", "body": "Hello"},
        {"to": "a@example.com", "bcc": "b@example.com\nX-Injected: 1", "subject": "Hi", "body": "Hello"},
        {"to": "a@example.com", "subject": "Hello\r\nBcc: evil@example.org", "body": "Hello"},
        {"to": "a@example.com", "subject": "Hello\n", "body": "Hello"},
        {"to": "a@example.com", "subject": "Hi", "body": "Hello", "in_reply_to": "<id@example.com>\r\nBcc: x@y.com"},
        {"to": "a@example.com", "subject": "Hi", "body": "Hello", "references": "<id@example.com>\nX: y"},
        {"to": "a@example.com", "subject": "Hi", "body": "Hello", "thread_id": "abc\n"},
    ]
    for bad_payload in crlf_cases:
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            validate_action_args("gmail.create_draft", bad_payload)

    # Invalid emails, empty to, bad thread_id, oversized fields
    with pytest.raises(ValueError, match="at least one valid email"):
        validate_action_args("gmail.create_draft", {"to": [], "subject": "Hi", "body": "Hello"})
    with pytest.raises(ValueError, match="not a valid email"):
        validate_action_args("gmail.create_draft", {"to": "not-an-email", "subject": "Hi", "body": "Hello"})
    with pytest.raises(ValueError, match="thread_id"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "thread_id": "bad/thread id"},
        )
    with pytest.raises(ValueError, match="thread_id"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "thread_id": "a" * 129},
        )
    with pytest.raises(ValueError, match="subject must be at most 500"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "s" * 501, "body": "Hello"},
        )
    with pytest.raises(ValueError, match="body must be at most 50000"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "b" * 50001},
        )
    with pytest.raises(ValueError, match="in_reply_to must be at most 500"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "in_reply_to": "r" * 501},
        )
    with pytest.raises(ValueError, match="references must be at most 2000"):
        validate_action_args(
            "gmail.create_draft",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "references": "r" * 2001},
        )


def test_validate_action_args_gmail_archive_thread() -> None:
    assert validate_action_args(
        "gmail.archive_thread",
        {"thread_id": "  18f123abc_XYZ-9  "},
    ) == {"thread_id": "18f123abc_XYZ-9"}

    with pytest.raises(ValueError, match="Missing required argument"):
        validate_action_args("gmail.archive_thread", {})

    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "gmail.archive_thread",
            {"thread_id": "18f123", "removeLabelIds": ["SENT"]},
        )

    for non_str_tid in (None, 123):
        with pytest.raises(TypeError, match="thread_id"):
            validate_action_args("gmail.archive_thread", {"thread_id": non_str_tid})

    for bad_tid in ("", "   ", "bad/thread", "../etc", "a" * 129):
        with pytest.raises(ValueError, match="thread_id"):
            validate_action_args("gmail.archive_thread", {"thread_id": bad_tid})

    for crlf_tid in ("18f123\r\n", "18f123\n", "18f123\x00"):
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            validate_action_args("gmail.archive_thread", {"thread_id": crlf_tid})


def test_validate_action_args_gmail_archive_threads() -> None:
    # Strips whitespace and deduplicates while preserving order
    assert validate_action_args(
        "gmail.archive_threads",
        {"thread_ids": ["  18f123_A  ", "18f456-B", "18f123_A"]},
    ) == {"thread_ids": ["18f123_A", "18f456-B"]}

    # Exactly 25 unique thread IDs allowed
    twenty_five = [f"thr-{i}" for i in range(25)]
    assert validate_action_args("gmail.archive_threads", {"thread_ids": twenty_five}) == {
        "thread_ids": twenty_five
    }

    with pytest.raises(ValueError, match="Missing required argument"):
        validate_action_args("gmail.archive_threads", {})

    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "gmail.archive_threads",
            {"thread_ids": ["18f123"], "removeLabelIds": ["SENT"]},
        )

    with pytest.raises(ValueError, match="1 to 25"):
        validate_action_args("gmail.archive_threads", {"thread_ids": []})

    with pytest.raises(ValueError, match="at most 25"):
        validate_action_args(
            "gmail.archive_threads",
            {"thread_ids": [f"thr-{i}" for i in range(26)]},
        )

    for non_seq in (None, 123, "18f123", b"18f123", {"a": "18f123"}):
        with pytest.raises(TypeError, match="thread_ids"):
            validate_action_args("gmail.archive_threads", {"thread_ids": non_seq})

    for non_str_item in (None, 123):
        with pytest.raises(TypeError, match="thread_id"):
            validate_action_args("gmail.archive_threads", {"thread_ids": ["ok-1", non_str_item]})

    for bad_tid in ("", "   ", "bad/thread", "../etc", "a" * 129):
        with pytest.raises(ValueError, match="thread_id"):
            validate_action_args("gmail.archive_threads", {"thread_ids": ["ok-1", bad_tid]})

    for crlf_tid in ("18f123\r\n", "18f123\n", "18f123\x00"):
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            validate_action_args("gmail.archive_threads", {"thread_ids": [crlf_tid]})


def test_resolve_gate_write_credentials_strict_separation_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_token = tmp_path / "brief_write_token.json"
    shared_oauth = tmp_path / "google_oauth.json"
    _write_oauth_file(shared_oauth, mode=0o600, client_id="shared-cid")

    # 1. Missing write token + fallback disabled -> immediate refusal
    cfg_strict = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        gate_allow_shared_oauth_fallback=False,
    )
    with pytest.raises(RuntimeError, match="gate_allow_shared_oauth_fallback is disabled"):
        resolve_gate_write_credentials(cfg_strict, fallback_oauth_path=shared_oauth)

    # 2. Missing write token + fallback enabled -> uses shared oauth for calendar,
    #    but STRICTLY REFUSES fallback for gmail.* actions
    captured_requests: list[dict[str, Any]] = []
    mock_scope = f"{CALENDAR_WRITE_SCOPE} {GMAIL_COMPOSE_SCOPE} {GMAIL_MODIFY_SCOPE}"

    def _fake_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        captured_requests.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "body": req.data.decode("utf-8") if req.data else "",
                "timeout": timeout,
            }
        )
        return _FakeHttpResponse(
            {
                "access_token": "ya29.write-access-token",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": mock_scope,
            }
        )

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _fake_urlopen)

    cfg_fallback = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        gate_allow_shared_oauth_fallback=True,
    )
    with pytest.raises(RuntimeError, match="shared fallback is strictly prohibited"):
        resolve_gate_write_credentials(
            cfg_fallback,
            action="gmail.create_draft",
            fallback_oauth_path=shared_oauth,
        )
    with pytest.raises(RuntimeError, match="shared fallback is strictly prohibited"):
        resolve_gate_write_credentials(
            cfg_fallback,
            action="gmail.archive_thread",
            fallback_oauth_path=shared_oauth,
        )
    with pytest.raises(RuntimeError, match="shared fallback is strictly prohibited"):
        resolve_gate_write_credentials(
            cfg_fallback,
            action="gmail.archive_threads",
            fallback_oauth_path=shared_oauth,
        )
    with pytest.raises(RuntimeError, match="strictly prohibited"):
        resolve_gate_write_credentials(
            cfg_fallback,
            action="gmail.send",
            fallback_oauth_path=shared_oauth,
        )

    res_fb = resolve_gate_write_credentials(
        cfg_fallback,
        action="calendar.create",
        now_fn=lambda: 1000.0,
        fallback_oauth_path=shared_oauth,
    )
    assert res_fb["used_shared_fallback"] is True
    assert res_fb["credentials_path"] == str(shared_oauth)
    assert res_fb["access_token"] == "ya29.write-access-token"
    assert res_fb["expires_at"] == 4600.0
    assert "client_id=shared-cid" in captured_requests[-1]["body"]

    # 3. Dedicated write token present with permissive mode logs warning and takes precedence
    _write_oauth_file(write_token, mode=0o644, client_id="dedicated-write-cid")
    with caplog.at_level(logging.WARNING):
        res_dedicated = resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.create_draft",
            now_fn=lambda: 2000.0,
            fallback_oauth_path=shared_oauth,
        )
    assert res_dedicated["used_shared_fallback"] is False
    assert res_dedicated["credentials_path"] == str(write_token)
    assert "client_id=dedicated-write-cid" in captured_requests[-1]["body"]
    assert "overly permissive mode" in caplog.text

    # gmail.send remains strictly refused even when dedicated write token exists
    with pytest.raises(RuntimeError, match="strictly prohibited"):
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.send",
            fallback_oauth_path=shared_oauth,
        )

    # 4. Scope verification: fail closed if token exchange returns non-empty scope missing action scope
    mock_scope = CALENDAR_WRITE_SCOPE  # missing gmail.compose and gmail.modify
    with pytest.raises(RuntimeError, match=GMAIL_COMPOSE_SCOPE):
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.create_draft",
            fallback_oauth_path=shared_oauth,
        )

    mock_scope = GMAIL_COMPOSE_SCOPE  # sufficient for create_draft, missing gmail.modify for archive_thread
    res_compose_draft = resolve_gate_write_credentials(
        cfg_strict,
        action="gmail.create_draft",
        fallback_oauth_path=shared_oauth,
    )
    assert res_compose_draft["access_token"] == "ya29.write-access-token"
    with pytest.raises(RuntimeError, match=GMAIL_MODIFY_SCOPE):
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.archive_thread",
            fallback_oauth_path=shared_oauth,
        )
    with pytest.raises(RuntimeError, match=GMAIL_MODIFY_SCOPE):
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.archive_threads",
            fallback_oauth_path=shared_oauth,
        )

    mock_scope = GMAIL_MODIFY_SCOPE  # satisfies gmail.create_draft, gmail.archive_thread, gmail.archive_threads
    assert (
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.create_draft",
            fallback_oauth_path=shared_oauth,
        )["access_token"]
        == "ya29.write-access-token"
    )
    assert (
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.archive_thread",
            fallback_oauth_path=shared_oauth,
        )["access_token"]
        == "ya29.write-access-token"
    )
    assert (
        resolve_gate_write_credentials(
            cfg_strict,
            action="gmail.archive_threads",
            fallback_oauth_path=shared_oauth,
        )["access_token"]
        == "ya29.write-access-token"
    )

    mock_scope = GMAIL_COMPOSE_SCOPE  # missing calendar.events
    with pytest.raises(RuntimeError, match=CALENDAR_WRITE_SCOPE):
        resolve_gate_write_credentials(
            cfg_strict,
            action="calendar.update",
            fallback_oauth_path=shared_oauth,
        )

    # 5. Token HTTP error never leaks client_secret or refresh_token
    def _failing_urlopen(req: Any, timeout: float = 15.0) -> Any:
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", hdrs=None, fp=io.BytesIO(b""))

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _failing_urlopen)
    with pytest.raises(RuntimeError) as exc_info:
        resolve_gate_write_credentials(cfg_strict, fallback_oauth_path=shared_oauth)
    msg = str(exc_info.value)
    assert "super-secret-value-do-not-leak" not in msg
    assert "refresh-secret-do-not-leak" not in msg


def test_build_oauth_consent_urls_never_leaks_client_secret(tmp_path: Path) -> None:
    # Nested Google Cloud "installed" structure
    oauth_path = tmp_path / "google_oauth.json"
    secret_val = "GOCSPX-TOP-SECRET-VALUE-999"
    oauth_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "12345.apps.googleusercontent.com",
                    "client_secret": secret_val,
                    "redirect_uris": ["http://localhost"],
                }
            }
        ),
        encoding="utf-8",
    )

    urls = build_oauth_consent_urls(oauth_path)
    assert set(urls.keys()) == {"readonly_url", "write_url"}

    ro_parsed = urllib.parse.urlparse(urls["readonly_url"])
    ro_qs = urllib.parse.parse_qs(ro_parsed.query)
    assert ro_qs["client_id"] == ["12345.apps.googleusercontent.com"]
    assert ro_qs["access_type"] == ["offline"]
    assert ro_qs["prompt"] == ["consent"]
    assert "gmail.readonly" in ro_qs["scope"][0]
    assert "calendar.readonly" in ro_qs["scope"][0]
    assert "calendar.events" not in ro_qs["scope"][0]
    assert "gmail.compose" not in ro_qs["scope"][0]
    assert "gmail.modify" not in ro_qs["scope"][0]
    assert "gmail.send" not in ro_qs["scope"][0]

    wr_parsed = urllib.parse.urlparse(urls["write_url"])
    wr_qs = urllib.parse.parse_qs(wr_parsed.query)
    assert wr_qs["client_id"] == ["12345.apps.googleusercontent.com"]
    assert wr_qs["access_type"] == ["offline"]
    assert wr_qs["prompt"] == ["consent"]
    assert wr_qs["scope"] == [WRITE_OAUTH_SCOPES]
    assert CALENDAR_WRITE_SCOPE in wr_qs["scope"][0]
    assert GMAIL_COMPOSE_SCOPE in wr_qs["scope"][0]
    assert GMAIL_MODIFY_SCOPE in wr_qs["scope"][0]
    assert "gmail.send" not in wr_qs["scope"][0]
    assert "mail.google.com" not in wr_qs["scope"][0]

    serialized = json.dumps(urls)
    assert secret_val not in serialized
    assert "client_secret" not in serialized


def test_exchange_oauth_authorization_code_roles_scopes_and_atomic_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_path = tmp_path / "google_oauth.json"
    secret_val = "GOCSPX-EXCHANGE-SECRET-999"
    client_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "cid-split-1",
                    "client_secret": secret_val,
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )

    token_requests: list[dict[str, Any]] = []
    mock_response_payload: dict[str, Any] = {}

    def _mock_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        body_qs = urllib.parse.parse_qs(req.data.decode("utf-8"))
        token_requests.append({"url": req.full_url, "form": body_qs, "timeout": timeout})
        return _FakeHttpResponse(mock_response_payload)

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _mock_urlopen)

    # 1. Read-only role extracts code from redirect URL and writes 0600 JSON
    ro_out = tmp_path / "secrets" / "brief_readonly_token.json"
    mock_response_payload = {
        "access_token": "ya29.ro-access",
        "refresh_token": "1//ro-refresh-secret",
        "expires_in": 3599,
        "token_type": "Bearer",
        "scope": READONLY_OAUTH_SCOPES,
    }
    ro_meta = exchange_oauth_authorization_code(
        "http://localhost/?code=4%2F0A-ro-code-123&scope=ignored",
        role="readonly",
        oauth_client_path=client_path,
        output_path=ro_out,
    )
    assert token_requests[-1]["form"]["code"] == ["4/0A-ro-code-123"]
    assert token_requests[-1]["form"]["grant_type"] == ["authorization_code"]
    assert ro_meta["role"] == "readonly"
    assert ro_meta["written"] is True
    assert ro_meta["output_path"] == str(ro_out)
    assert (ro_out.stat().st_mode & 0o777) == 0o600
    ro_dumped = json.dumps(ro_meta)
    assert secret_val not in ro_dumped
    assert "1//ro-refresh-secret" not in ro_dumped
    assert "ya29.ro-access" not in ro_dumped

    # 2. Write role with raw code writes flat 0600 JSON usable by resolve_gate_write_credentials
    wr_out = tmp_path / "secrets" / "brief_write_token.json"
    mock_response_payload = {
        "access_token": "ya29.wr-access",
        "refresh_token": "1//wr-refresh-secret",
        "expires_in": 3600,
        "token_type": "Bearer",
        "scope": WRITE_OAUTH_SCOPES,
    }
    wr_meta = exchange_oauth_authorization_code(
        "4/0A-raw-write-code",
        role="write",
        oauth_client_path=client_path,
        output_path=wr_out,
    )
    assert token_requests[-1]["form"]["code"] == ["4/0A-raw-write-code"]
    assert wr_meta["role"] == "write"
    assert (wr_out.stat().st_mode & 0o777) == 0o600
    wr_written = json.loads(wr_out.read_text(encoding="utf-8"))
    assert wr_written["client_id"] == "cid-split-1"
    assert wr_written["refresh_token"] == "1//wr-refresh-secret"
    assert wr_written["role"] == "write"

    # Verify resolve_gate_write_credentials loads the newly written write token
    cfg_written = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=wr_out,
        gate_allow_shared_oauth_fallback=False,
    )
    resolved = resolve_gate_write_credentials(cfg_written, action="gmail.create_draft")
    assert resolved["access_token"] == "ya29.wr-access"
    resolved_archive = resolve_gate_write_credentials(cfg_written, action="gmail.archive_thread")
    assert resolved_archive["access_token"] == "ya29.wr-access"

    # 3. Missing refresh_token rejected
    mock_response_payload = {"access_token": "ya29.no-rt", "scope": WRITE_OAUTH_SCOPES}
    with pytest.raises(RuntimeError, match="missing refresh_token"):
        exchange_oauth_authorization_code("4/code", role="write", oauth_client_path=client_path)

    # 4. Scope mismatches & forbidden scopes rejected
    mock_response_payload = {
        "access_token": "ya29.bad-scope",
        "refresh_token": "1//rt",
        "scope": READONLY_OAUTH_SCOPES,
    }
    with pytest.raises(RuntimeError, match="missing required scope"):
        exchange_oauth_authorization_code("4/code", role="write", oauth_client_path=client_path)

    mock_response_payload = {
        "access_token": "ya29.no-modify",
        "refresh_token": "1//rt",
        "scope": f"{CALENDAR_WRITE_SCOPE} {GMAIL_COMPOSE_SCOPE}",
    }
    with pytest.raises(RuntimeError, match="missing required scope"):
        exchange_oauth_authorization_code("4/code", role="write", oauth_client_path=client_path)

    for forbidden_scope in (
        "https://www.googleapis.com/auth/gmail.send",
        "https://mail.google.com/",
    ):
        mock_response_payload = {
            "access_token": "ya29.forbidden-scope",
            "refresh_token": "1//rt",
            "scope": f"{WRITE_OAUTH_SCOPES} {forbidden_scope}",
        }
        with pytest.raises(RuntimeError, match="prohibited scope"):
            exchange_oauth_authorization_code("4/code", role="write", oauth_client_path=client_path)

        mock_response_payload = {
            "access_token": "ya29.ro-forbidden-scope",
            "refresh_token": "1//rt",
            "scope": f"{READONLY_OAUTH_SCOPES} {forbidden_scope}",
        }
        with pytest.raises(RuntimeError, match="prohibited scope"):
            exchange_oauth_authorization_code("4/code", role="readonly", oauth_client_path=client_path)

    for ro_forbidden in (GMAIL_COMPOSE_SCOPE, GMAIL_MODIFY_SCOPE, CALENDAR_WRITE_SCOPE):
        mock_response_payload = {
            "access_token": "ya29.ro-with-write",
            "refresh_token": "1//rt",
            "scope": f"{READONLY_OAUTH_SCOPES} {ro_forbidden}",
        }
        with pytest.raises(RuntimeError, match="prohibited scope"):
            exchange_oauth_authorization_code("4/code", role="readonly", oauth_client_path=client_path)

    # 5. OAuth redirect error & bad role rejected
    with pytest.raises(RuntimeError, match="access_denied"):
        exchange_oauth_authorization_code(
            "http://localhost/?error=access_denied",
            role="write",
            oauth_client_path=client_path,
        )
    with pytest.raises(ValueError, match="Unsupported OAuth role"):
        exchange_oauth_authorization_code("4/code", role="admin", oauth_client_path=client_path)


def test_google_gmail_draft_write_client_mime_threading_and_401_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_token = _write_oauth_file(tmp_path / "brief_write_token.json", mode=0o600)
    cfg = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=False,
    )

    # MIME & threading header encoding
    raw_b64 = GoogleGmailDraftWriteClient.build_raw_mime_message(
        to=["coach@example.org", "owner@example.com"],
        cc=["team@example.org"],
        bcc="bcc@example.com",
        subject="Practice — Saturday",
        body="See you at 09:00 PT.\nBring water.",
        in_reply_to="<orig-1@mail.example.com>",
        references="<root-0@mail.example.com> <orig-1@mail.example.com>",
    )
    decoded_bytes = base64.urlsafe_b64decode(raw_b64.encode("ascii"))
    parsed_msg = email.message_from_bytes(decoded_bytes, policy=email.policy.default)
    assert parsed_msg["To"] == "coach@example.org, owner@example.com"
    assert parsed_msg["Cc"] == "team@example.org"
    assert parsed_msg["Bcc"] == "bcc@example.com"
    assert parsed_msg["Subject"] == "Practice — Saturday"
    assert parsed_msg["In-Reply-To"] == "<orig-1@mail.example.com>"
    assert parsed_msg["References"] == "<root-0@mail.example.com> <orig-1@mail.example.com>"
    assert "Bring water." in parsed_msg.get_content()

    # 401 triggers single forced token refresh and retries draft POST
    token_seq = iter(["ya29.expired-token", "ya29.fresh-token"])
    draft_attempts = 0
    seen_calls: list[dict[str, Any]] = []

    def _mock_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        nonlocal draft_attempts
        url = req.full_url
        method = req.get_method()
        raw_body = req.data.decode("utf-8") if req.data else ""
        headers = {k.lower(): v for k, v in req.header_items()}
        seen_calls.append({"url": url, "method": method, "body": raw_body, "headers": headers})

        if url == "https://oauth2.googleapis.com/token":
            return _FakeHttpResponse(
                {
                    "access_token": next(token_seq),
                    "expires_in": 3600,
                    "scope": WRITE_OAUTH_SCOPES,
                }
            )
        if url == f"{GMAIL_API_BASE}/users/me/drafts" and method == "POST":
            draft_attempts += 1
            if draft_attempts == 1:
                assert headers["authorization"] == "Bearer ya29.expired-token"
                raise urllib.error.HTTPError(url, 401, "Unauthorized", hdrs=None, fp=io.BytesIO(b""))
            assert headers["authorization"] == "Bearer ya29.fresh-token"
            return _FakeHttpResponse(
                {
                    "id": "r-draft-100",
                    "message": {
                        "id": "18f-msg-200",
                        "threadId": "18f-thread-9",
                        "labelIds": ["DRAFT"],
                    },
                }
            )
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _mock_urlopen)

    client = GoogleGmailDraftWriteClient(cfg, now_fn=lambda: 5000.0)
    resp = client.create_draft(
        {
            "message": {
                "raw": raw_b64,
                "threadId": "18f-thread-9",
            }
        }
    )
    assert resp["id"] == "r-draft-100"
    assert draft_attempts == 2
    assert len(seen_calls) == 4  # token1 -> 401 draft -> token2 -> 200 draft


def test_execute_action_dry_run_and_live_http_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_token = _write_oauth_file(tmp_path / "brief_write_token.json", mode=0o600)
    cfg_dry = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=True,
    )

    def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Dry-run must not make network calls")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _forbid_network)

    dry_receipt = execute_action(
        "calendar.create",
        {
            "summary": "Coach Call",
            "start": "2026-11-24T14:00:00",
            "end": "2026-11-24T14:30:00",
            "attendees": ["coach@example.org"],
        },
        cfg_dry,
    )
    assert dry_receipt["dry_run"] is True
    assert dry_receipt["calendar_id"] == "primary"
    assert dry_receipt["event_id"].startswith("dryrun-")
    assert dry_receipt["summary"] == "Coach Call"
    assert dry_receipt["start_pt"] == "2026-11-24 14:00 PT"
    assert dry_receipt["end_pt"] == "2026-11-24 14:30 PT"
    assert dry_receipt["html_link"]

    # Dry-run gmail.create_draft returns deterministic receipt without network calls
    dry_draft = execute_action(
        "gmail.create_draft",
        {
            "to": ["Coach <coach@example.org>"],
            "cc": ["owner@example.com"],
            "subject": "Game Snacks",
            "body": "We can bring oranges.",
            "thread_id": "thr-42",
        },
        cfg_dry,
    )
    assert dry_draft["dry_run"] is True
    assert dry_draft["action"] == "gmail.create_draft"
    assert dry_draft["draft_id"].startswith("dryrun-")
    assert dry_draft["message_id"].startswith("dryrun-msg-")
    assert dry_draft["thread_id"] == "thr-42"
    assert dry_draft["to"] == ["coach@example.org"]
    assert dry_draft["cc"] == ["owner@example.com"]
    assert dry_draft["subject"] == "Game Snacks"
    assert dry_draft["gmail_url"].startswith("https://mail.google.com/mail/u/0/#drafts?compose=")
    assert len(dry_draft["proposal_hash"]) == 64

    # Live execution via GoogleCalendarWriteClient + GoogleGmailDraftWriteClient + mocked urllib
    http_calls: list[dict[str, Any]] = []

    def _mock_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        url = req.full_url
        method = req.get_method()
        raw_body = req.data.decode("utf-8") if req.data else ""
        http_calls.append({"url": url, "method": method, "body": raw_body, "headers": dict(req.headers)})

        if url == "https://oauth2.googleapis.com/token":
            return _FakeHttpResponse({"access_token": "ya29.live-write-token", "expires_in": 3600})
        if method == "POST" and "/calendars/primary%40group.calendar.google.com/events" in url:
            return _FakeHttpResponse(
                {
                    "id": "created-evt-1",
                    "htmlLink": "https://calendar.google.com/event?eid=created-evt-1",
                    "summary": "Team Lunch",
                    "start": {"dateTime": "2026-11-24T12:00:00-08:00"},
                    "end": {"dateTime": "2026-11-24T13:00:00-08:00"},
                }
            )
        if method == "PATCH" and "/calendars/primary/events/evt%2Fspecial%201" in url:
            return _FakeHttpResponse(
                {
                    "id": "evt/special 1",
                    "htmlLink": "https://calendar.google.com/event?eid=patched",
                    "summary": "Updated Title",
                    "start": {"dateTime": "2026-11-24T15:00:00-08:00"},
                    "end": {"dateTime": "2026-11-24T16:00:00-08:00"},
                }
            )
        if method == "POST" and url == f"{GMAIL_API_BASE}/users/me/drafts":
            return _FakeHttpResponse(
                {
                    "id": "r-live-draft-7",
                    "message": {
                        "id": "18f-live-msg-7",
                        "threadId": "thr-live-99",
                        "labelIds": ["DRAFT"],
                    },
                }
            )
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _mock_urlopen)

    cfg_live = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=False,
    )
    client = GoogleCalendarWriteClient(cfg_live, now_fn=lambda: 5000.0)

    create_receipt = execute_action(
        "calendar.create",
        {
            "calendar_id": "primary@group.calendar.google.com",
            "summary": "Team Lunch",
            "start": "2026-11-24T12:00:00",
            "end": "2026-11-24T13:00:00",
            "attendees": ["owner@example.com"],
        },
        cfg_live,
        api_client=client,
    )
    assert create_receipt["dry_run"] is False
    assert create_receipt["event_id"] == "created-evt-1"
    assert create_receipt["html_link"] == "https://calendar.google.com/event?eid=created-evt-1"
    assert create_receipt["summary"] == "Team Lunch"
    assert create_receipt["start_pt"] == "2026-11-24 12:00 PT"
    assert create_receipt["end_pt"] == "2026-11-24 13:00 PT"
    assert create_receipt["calendar_id"] == "primary@group.calendar.google.com"

    # Verify token was cached on second call and event_id is URL-encoded
    update_receipt = execute_action(
        "calendar.update",
        {
            "event_id": "evt/special 1",
            "summary": "Updated Title",
            "start": "2026-11-24T15:00:00",
            "end": "2026-11-24T16:00:00",
        },
        cfg_live,
        api_client=client,
    )
    assert update_receipt["dry_run"] is False
    assert update_receipt["event_id"] == "evt/special 1"
    assert update_receipt["summary"] == "Updated Title"
    assert update_receipt["start_pt"] == "2026-11-24 15:00 PT"
    assert update_receipt["end_pt"] == "2026-11-24 16:00 PT"

    # Live gmail.create_draft receipt
    draft_receipt = execute_action(
        "gmail.create_draft",
        {
            "to": "coach@example.org",
            "cc": ["parent@example.com"],
            "subject": "Roster Question",
            "body": "Is Saturday still on?",
            "thread_id": "thr-live-99",
            "in_reply_to": "<msg-0@mail.example.com>",
        },
        cfg_live,
    )
    assert draft_receipt["dry_run"] is False
    assert draft_receipt["action"] == "gmail.create_draft"
    assert draft_receipt["draft_id"] == "r-live-draft-7"
    assert draft_receipt["message_id"] == "18f-live-msg-7"
    assert draft_receipt["thread_id"] == "thr-live-99"
    assert draft_receipt["to"] == ["coach@example.org"]
    assert draft_receipt["cc"] == ["parent@example.com"]
    assert draft_receipt["subject"] == "Roster Question"
    assert draft_receipt["gmail_url"] == "https://mail.google.com/mail/u/0/#drafts?compose=18f-live-msg-7"

    draft_http_payload = json.loads(http_calls[-1]["body"])
    assert draft_http_payload["message"]["threadId"] == "thr-live-99"
    raw_mime = base64.urlsafe_b64decode(draft_http_payload["message"]["raw"].encode("ascii"))
    parsed_live_mime = email.message_from_bytes(raw_mime, policy=email.policy.default)
    assert parsed_live_mime["In-Reply-To"] == "<msg-0@mail.example.com>"
    assert "Is Saturday still on?" in parsed_live_mime.get_content()

    # 1 calendar token + 1 POST + 1 PATCH + 1 gmail token + 1 gmail draft POST = 5 calls
    assert len(http_calls) == 5
    assert http_calls[1]["method"] == "POST"
    assert http_calls[2]["method"] == "PATCH"
    assert http_calls[4]["method"] == "POST"
    post_payload = json.loads(http_calls[1]["body"])
    assert post_payload["attendees"] == [{"email": "owner@example.com"}]

    # Secrets must never appear in receipts
    for receipt in (create_receipt, update_receipt, draft_receipt):
        dumped = json.dumps(receipt)
        assert "ya29.live-write-token" not in dumped
        assert "super-secret-value-do-not-leak" not in dumped
        assert "refresh-secret-do-not-leak" not in dumped


def test_gmail_archive_thread_client_scope_cache_and_execute_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_token = _write_oauth_file(tmp_path / "brief_write_token.json", mode=0o600)
    cfg_dry = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=True,
    )

    def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Dry-run must not make network calls")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _forbid_network)

    dry_archive = execute_action(
        "gmail.archive_thread",
        {"thread_id": "18f-thr-1"},
        cfg_dry,
    )
    assert dry_archive == {
        "dry_run": True,
        "action": "gmail.archive_thread",
        "thread_id": "18f-thr-1",
        "archived": True,
        "removed_labels": ["INBOX"],
        "gmail_url": "https://mail.google.com/mail/u/0/#all/18f-thr-1",
        "proposal_hash": canonical_proposal_hash("gmail.archive_thread", {"thread_id": "18f-thr-1"}),
    }

    # Client with cached gmail.compose-only token must NOT reuse it for gmail.archive_thread
    cfg_live = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=False,
    )
    granted_scope = GMAIL_COMPOSE_SCOPE
    calls: list[dict[str, Any]] = []

    def _mock_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        url = req.full_url
        method = req.get_method()
        raw_body = req.data.decode("utf-8") if req.data else ""
        calls.append({"url": url, "method": method, "body": raw_body})
        if url == "https://oauth2.googleapis.com/token":
            return _FakeHttpResponse(
                {
                    "access_token": "ya29.scoped-token",
                    "expires_in": 3600,
                    "scope": granted_scope,
                }
            )
        if url == f"{GMAIL_API_BASE}/users/me/drafts" and method == "POST":
            return _FakeHttpResponse({"id": "d-1", "message": {"id": "m-1", "threadId": "t-1"}})
        if url == f"{GMAIL_API_BASE}/users/me/threads/18f-thr-1/modify" and method == "POST":
            return _FakeHttpResponse({"id": "18f-thr-1", "historyId": "999"})
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _mock_urlopen)

    compose_only_client = GoogleGmailDraftWriteClient(cfg_live, now_fn=lambda: 5000.0)
    compose_only_client.create_draft({"to": "a@example.com", "subject": "Hi", "body": "Hello"})
    with pytest.raises(RuntimeError, match=GMAIL_MODIFY_SCOPE):
        compose_only_client.archive_thread("18f-thr-1")
    # Verify no modify request was ever dispatched
    assert all("/modify" not in call["url"] for call in calls)

    # Invalid thread_id rejected before any HTTP call
    calls.clear()
    with pytest.raises(ValueError, match="thread_id"):
        compose_only_client.archive_thread("bad/id")
    with pytest.raises(ValueError, match="CR, LF, or NUL"):
        compose_only_client.archive_thread("18f-thr-1\r\n")
    assert calls == []

    # With WRITE_OAUTH_SCOPES, cached token is shared across create_draft and archive_thread
    granted_scope = WRITE_OAUTH_SCOPES
    full_client = GoogleGmailDraftWriteClient(cfg_live, now_fn=lambda: 5000.0)
    full_client.create_draft({"to": "a@example.com", "subject": "Hi", "body": "Hello"})
    live_archive = execute_action(
        "gmail.archive_thread",
        {"thread_id": "18f-thr-1"},
        cfg_live,
        api_client=full_client,
    )
    assert live_archive == {
        "dry_run": False,
        "action": "gmail.archive_thread",
        "thread_id": "18f-thr-1",
        "archived": True,
        "removed_labels": ["INBOX"],
        "gmail_url": "https://mail.google.com/mail/u/0/#all/18f-thr-1",
        "proposal_hash": canonical_proposal_hash("gmail.archive_thread", {"thread_id": "18f-thr-1"}),
    }
    # 1 token + 1 draft POST + 1 threads/modify POST = 3 calls
    assert len(calls) == 3
    assert calls[2]["url"] == f"{GMAIL_API_BASE}/users/me/threads/18f-thr-1/modify"
    assert calls[2]["method"] == "POST"
    assert json.loads(calls[2]["body"]) == {"removeLabelIds": ["INBOX"]}


def test_gmail_archive_threads_scope_dry_run_and_partial_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_token = _write_oauth_file(tmp_path / "brief_write_token.json", mode=0o600)
    cfg_dry = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=True,
    )

    def _forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Dry-run must not make network calls")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _forbid_network)

    dry_batch = execute_action(
        "gmail.archive_threads",
        {"thread_ids": ["thr-1", "thr-2", "thr-1"]},
        cfg_dry,
    )
    assert dry_batch == {
        "dry_run": True,
        "action": "gmail.archive_threads",
        "thread_ids": ["thr-1", "thr-2"],
        "archived_thread_ids": ["thr-1", "thr-2"],
        "errors": [],
        "archived_count": 2,
        "error_count": 0,
        "removed_labels": ["INBOX"],
        "proposal_hash": canonical_proposal_hash(
            "gmail.archive_threads", {"thread_ids": ["thr-1", "thr-2"]}
        ),
    }

    # Compose-only token must fail closed with RuntimeError before any modify calls
    cfg_live = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        gate_write_token_path=write_token,
        dry_run=False,
    )
    granted_scope = GMAIL_COMPOSE_SCOPE
    calls: list[dict[str, Any]] = []

    def _mock_urlopen(req: Any, timeout: float = 15.0) -> _FakeHttpResponse:
        del timeout
        url = req.full_url
        method = req.get_method()
        raw_body = req.data.decode("utf-8") if req.data else ""
        calls.append({"url": url, "method": method, "body": raw_body})
        if url == "https://oauth2.googleapis.com/token":
            return _FakeHttpResponse(
                {
                    "access_token": "ya29.batch-token",
                    "expires_in": 3600,
                    "scope": granted_scope,
                }
            )
        if url == f"{GMAIL_API_BASE}/users/me/threads/thr-fail/modify" and method == "POST":
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b""))
        if url.startswith(f"{GMAIL_API_BASE}/users/me/threads/") and url.endswith("/modify"):
            tid = url.rsplit("/", 2)[-2]
            return _FakeHttpResponse({"id": tid, "historyId": "999"})
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr("tools.brief.actions.urllib.request.urlopen", _mock_urlopen)

    with pytest.raises(RuntimeError, match=GMAIL_MODIFY_SCOPE):
        execute_action("gmail.archive_threads", {"thread_ids": ["thr-1", "thr-2"]}, cfg_live)
    assert all("/modify" not in c["url"] for c in calls)

    # With GMAIL_MODIFY_SCOPE, batch archives valid threads and reports per-thread errors
    calls.clear()
    granted_scope = GMAIL_MODIFY_SCOPE
    client = GoogleGmailDraftWriteClient(cfg_live, now_fn=lambda: 5000.0)
    live_batch = execute_action(
        "gmail.archive_threads",
        {"thread_ids": ["thr-1", "thr-fail", "thr-3"]},
        cfg_live,
        api_client=client,
    )
    assert live_batch["dry_run"] is False
    assert live_batch["action"] == "gmail.archive_threads"
    assert live_batch["thread_ids"] == ["thr-1", "thr-fail", "thr-3"]
    assert live_batch["archived_thread_ids"] == ["thr-1", "thr-3"]
    assert live_batch["archived_count"] == 2
    assert live_batch["error_count"] == 1
    assert len(live_batch["errors"]) == 1
    assert live_batch["errors"][0]["thread_id"] == "thr-fail"
    assert "404" in live_batch["errors"][0]["error"]
    assert live_batch["removed_labels"] == ["INBOX"]

    # 1 token fetch + 3 thread modify POSTs
    assert len(calls) == 4
    modify_calls = [c for c in calls if "/modify" in c["url"]]
    assert [c["url"] for c in modify_calls] == [
        f"{GMAIL_API_BASE}/users/me/threads/thr-1/modify",
        f"{GMAIL_API_BASE}/users/me/threads/thr-fail/modify",
        f"{GMAIL_API_BASE}/users/me/threads/thr-3/modify",
    ]
    assert all(json.loads(c["body"]) == {"removeLabelIds": ["INBOX"]} for c in modify_calls)


def test_validate_action_args_tasks_reschedule() -> None:
    # Date-only YYYY-MM-DD by task_id
    by_id = validate_action_args(
        "tasks.reschedule",
        {"task_id": 7, "due": "2026-12-08"},
    )
    assert by_id == {"task_id": 7, "due": "2026-12-08"}

    # Naive ISO-8601 datetime localized to config timezone (-08:00 in Dec PT)
    by_title = validate_action_args(
        "tasks.reschedule",
        {"title": "  Pay water bill  ", "due": "2026-12-08T14:30:00"},
    )
    assert by_title == {
        "title": "Pay water bill",
        "due": "2026-12-08T14:30:00-08:00",
    }

    # UTC ISO-8601 timestamp converted to local timezone (crosses date boundary in PT)
    utc_converted = validate_action_args(
        "tasks.reschedule",
        {"task_id": 3, "title": "Submit forms", "due": "2026-12-09T02:00:00Z"},
    )
    assert utc_converted == {
        "task_id": 3,
        "title": "Submit forms",
        "due": "2026-12-08T18:00:00-08:00",
    }

    # Explicit None for unused selector is omitted when the other selector is valid
    assert validate_action_args(
        "tasks.reschedule",
        {"task_id": None, "title": "Call dentist", "due": "2026-12-10"},
    ) == {"title": "Call dentist", "due": "2026-12-10"}

    # Unknown keys rejected
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "tasks.reschedule",
            {"task_id": 1, "due": "2026-12-08", "priority": "p1"},
        )

    # Missing/null/empty/invalid/CRLF due rejected
    with pytest.raises(ValueError, match="Missing required argument"):
        validate_action_args("tasks.reschedule", {"task_id": 1})
    with pytest.raises(TypeError, match="due"):
        validate_action_args("tasks.reschedule", {"task_id": 1, "due": 20261208})
    for bad_due in (None, "", "   ", "2026-02-30", "tomorrow"):
        with pytest.raises(ValueError, match="due"):
            validate_action_args("tasks.reschedule", {"task_id": 1, "due": bad_due})
    for crlf_due in ("2026-12-08\r\n", "2026-12-08\n", "2026-12-08\x00"):
        with pytest.raises(ValueError, match="CR, LF, or NUL"):
            validate_action_args("tasks.reschedule", {"task_id": 1, "due": crlf_due})

    # Missing both task_id and title rejected
    for missing_target in (
        {"due": "2026-12-08"},
        {"task_id": None, "title": None, "due": "2026-12-08"},
    ):
        with pytest.raises(ValueError, match="requires either 'task_id' or 'title'"):
            validate_action_args("tasks.reschedule", missing_target)

    # Invalid task_id types and non-positive integers rejected
    for bad_type_id in (True, "7", 1.5):
        with pytest.raises(TypeError, match="task_id"):
            validate_action_args("tasks.reschedule", {"task_id": bad_type_id, "due": "2026-12-08"})
    for bad_val_id in (0, -3):
        with pytest.raises(ValueError, match="task_id"):
            validate_action_args("tasks.reschedule", {"task_id": bad_val_id, "due": "2026-12-08"})

    # Invalid title rejected (CRLF, empty, non-str, oversized)
    with pytest.raises(TypeError, match="title"):
        validate_action_args("tasks.reschedule", {"title": 123, "due": "2026-12-08"})
    for bad_title in ("", "   "):
        with pytest.raises(ValueError, match="title"):
            validate_action_args("tasks.reschedule", {"title": bad_title, "due": "2026-12-08"})
    with pytest.raises(ValueError, match="CR, LF, or NUL"):
        validate_action_args(
            "tasks.reschedule", {"title": "Pay bill\r\n", "due": "2026-12-08"}
        )
    with pytest.raises(ValueError, match="title must be at most 500"):
        validate_action_args(
            "tasks.reschedule", {"title": "t" * 501, "due": "2026-12-08"}
        )


def test_execute_action_tasks_reschedule_dry_run_and_live_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks_file = tmp_path / "tasks.json"
    initial_tasks = [
        {
            "id": 10,
            "title": "Pay water bill",
            "priority": "p1",
            "status": "pending",
            "due": "2026-12-01",
            "target_time_pt": "Tue Dec 01 @ 9:00 AM PT",
            "updated": "2026-11-30 10:00",
        },
        {
            "id": 11,
            "title": "Pay water bill",
            "priority": "p2",
            "status": "completed",
            "due": "2026-10-01",
            "updated": "2026-10-01 10:00",
        },
        {
            "id": 12,
            "title": "Follow up with school",
            "priority": "p2",
            "status": "pending",
            "due": "2026-12-02",
        },
        {
            "id": 13,
            "title": "Follow up with school",
            "priority": "p2",
            "status": "in_progress",
            "due": "2026-12-03",
        },
    ]
    tasks_file.write_text(json.dumps(initial_tasks, indent=2), encoding="utf-8")
    before_bytes = tasks_file.read_bytes()

    # Dry-run must not mutate tasks.json or invoke google_tasks_sync
    import tools.google_tasks_sync as gsync

    def _forbid_sync(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("sync_tasks must not be called in dry-run or isolated tests")

    monkeypatch.setattr(gsync, "sync_tasks", _forbid_sync)

    cfg_dry = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=tasks_file,
        dry_run=True,
    )
    dry_receipt = execute_action(
        "tasks.reschedule",
        {"task_id": 10, "title": "Pay water bill", "due": "2026-12-08"},
        cfg_dry,
    )
    assert dry_receipt == {
        "dry_run": True,
        "action": "tasks.reschedule",
        "task_id": 10,
        "title": "Pay water bill",
        "due": "2026-12-08",
        "due_iso": "2026-12-08",
        "target_time_pt": "Tue Dec 08 @ 9:00 AM PT",
        "synced": False,
        "proposal_hash": canonical_proposal_hash(
            "tasks.reschedule",
            {"task_id": 10, "title": "Pay water bill", "due": "2026-12-08"},
        ),
    }
    assert tasks_file.read_bytes() == before_bytes

    # Live mode without personal_tasks_path fails closed instead of mutating host tasks.json
    cfg_unconfigured = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=None,
        dry_run=False,
    )
    with pytest.raises(RuntimeError, match="personal_tasks_path is not configured"):
        execute_action("tasks.reschedule", {"task_id": 10, "due": "2026-12-08"}, cfg_unconfigured)

    # Live mode with isolated personal_tasks_path: reschedule by task_id
    cfg_live = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=tasks_file,
        dry_run=False,
    )
    live_by_id = execute_action(
        "tasks.reschedule",
        {"task_id": 10, "due": "2026-12-09T15:45:00"},
        cfg_live,
    )
    assert live_by_id["dry_run"] is False
    assert live_by_id["action"] == "tasks.reschedule"
    assert live_by_id["task_id"] == 10
    assert live_by_id["title"] == "Pay water bill"
    assert live_by_id["previous_due"] == "2026-12-01"
    assert live_by_id["due"] == "2026-12-09"
    assert live_by_id["due_iso"] == "2026-12-09T15:45:00-08:00"
    assert live_by_id["target_time_pt"] == "Wed Dec 09 @ 3:45 PM PT"
    assert live_by_id["synced"] is False

    updated_list = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert updated_list[0]["due"] == "2026-12-09"
    assert updated_list[0]["target_time_pt"] == "Wed Dec 09 @ 3:45 PM PT"
    assert updated_list[1]["due"] == "2026-10-01"  # untouched completed task
    assert list(tmp_path.glob("*.tmp*")) == []

    # Live reschedule by unique active title (ignores completed duplicate #11)
    live_by_title = execute_action(
        "tasks.reschedule",
        {"title": "  pay WATER bill ", "due": "2026-12-12"},
        cfg_live,
    )
    assert live_by_title["task_id"] == 10
    assert live_by_title["previous_due"] == "2026-12-09"
    assert live_by_title["due"] == "2026-12-12"
    assert live_by_title["target_time_pt"] == "Sat Dec 12 @ 9:00 AM PT"

    # 0-match (missing task_id, missing title) and ambiguous multi-match rejected cleanly
    before_err = tasks_file.read_bytes()
    with pytest.raises(ValueError, match="Task #999 not found"):
        execute_action("tasks.reschedule", {"task_id": 999, "due": "2026-12-15"}, cfg_live)
    with pytest.raises(ValueError, match="No active task found"):
        execute_action(
            "tasks.reschedule", {"title": "Nonexistent task", "due": "2026-12-15"}, cfg_live
        )
    with pytest.raises(ValueError, match="Ambiguous task title"):
        execute_action(
            "tasks.reschedule",
            {"title": "Follow up with school", "due": "2026-12-15"},
            cfg_live,
        )
    assert tasks_file.read_bytes() == before_err

    # Injectable sync_fn on LocalTasksWriteClient works cleanly
    sync_calls: list[bool] = []
    client_with_sync = LocalTasksWriteClient(
        cfg_live,
        sync_fn=lambda quiet=True: sync_calls.append(quiet) or {"ok": True},
        now_fn=lambda: 1796697911.0,
    )
    synced_receipt = execute_action(
        "tasks.reschedule",
        {"task_id": 12, "due": "2026-12-14"},
        cfg_live,
        api_client=client_with_sync,
    )
    assert synced_receipt["synced"] is True
    assert sync_calls == [True]
    assert json.loads(tasks_file.read_text(encoding="utf-8"))[2]["due"] == "2026-12-14"


def test_validate_action_args_tasks_reschedule_batch() -> None:
    # Top-level default due applied when item omits due; per-item due overrides default
    batch_norm = validate_action_args(
        "tasks.reschedule_batch",
        {
            "tasks": [
                {"task_id": 7},
                {"title": "  Pay water bill  ", "due": "2026-12-13"},
                {"task_id": 9, "title": "Submit forms", "due": None},
            ],
            "due": "2026-12-12",
        },
    )
    assert batch_norm == {
        "tasks": [
            {"task_id": 7, "due": "2026-12-12"},
            {"title": "Pay water bill", "due": "2026-12-13"},
            {"task_id": 9, "title": "Submit forms", "due": "2026-12-12"},
        ],
        "due": "2026-12-12",
    }
    # Idempotent on normalized output
    assert validate_action_args("tasks.reschedule_batch", batch_norm) == batch_norm

    # Per-item due dates without top-level default due
    per_item_only = validate_action_args(
        "tasks.reschedule_batch",
        {
            "tasks": [
                {"task_id": 1, "due": "2026-12-12"},
                {"title": "Call vet", "due": "2026-12-14T09:30:00"},
            ]
        },
    )
    assert per_item_only == {
        "tasks": [
            {"task_id": 1, "due": "2026-12-12"},
            {"title": "Call vet", "due": "2026-12-14T09:30:00-08:00"},
        ]
    }

    # Exactly 25 tasks allowed; 0 or 26 rejected
    twenty_five = [{"task_id": i + 1} for i in range(25)]
    validated_25 = validate_action_args(
        "tasks.reschedule_batch",
        {"tasks": twenty_five, "due": "2026-12-12"},
    )
    assert len(validated_25["tasks"]) == 25

    with pytest.raises(ValueError, match="Missing required argument"):
        validate_action_args("tasks.reschedule_batch", {"due": "2026-12-12"})
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 1}], "due": "2026-12-12", "extra": True},
        )
    with pytest.raises(ValueError, match="1 to 25"):
        validate_action_args("tasks.reschedule_batch", {"tasks": [], "due": "2026-12-12"})
    with pytest.raises(ValueError, match="at most 25"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": i + 1} for i in range(26)], "due": "2026-12-12"},
        )

    for bad_seq in (None, 123, "task-1", b"task-1", {"task_id": 1}):
        with pytest.raises(TypeError, match="tasks must be a list"):
            validate_action_args("tasks.reschedule_batch", {"tasks": bad_seq, "due": "2026-12-12"})
    with pytest.raises(TypeError, match=r"tasks\[0\] must be a mapping"):
        validate_action_args("tasks.reschedule_batch", {"tasks": ["Pay bill"], "due": "2026-12-12"})

    # Item missing due when no top-level due is provided
    with pytest.raises(ValueError, match="requires 'due'"):
        validate_action_args("tasks.reschedule_batch", {"tasks": [{"task_id": 1}]})
    with pytest.raises(ValueError, match="requires 'due'"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 1}], "due": None},
        )
    with pytest.raises(ValueError, match="due cannot be null"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 1, "due": None}]},
        )

    # Item missing both task_id and title, or invalid due/task_id/title
    with pytest.raises(ValueError, match="requires either 'task_id' or 'title'"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"due": "2026-12-12"}]},
        )
    with pytest.raises(ValueError, match="Unsupported argument"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 1, "priority": "p1"}], "due": "2026-12-12"},
        )
    for bad_due in ("weekend", "2026-02-30", "", "2026-12-12\r\n"):
        with pytest.raises(ValueError):
            validate_action_args(
                "tasks.reschedule_batch",
                {"tasks": [{"task_id": 1}], "due": bad_due},
            )
    with pytest.raises(TypeError, match="task_id"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": True}], "due": "2026-12-12"},
        )
    with pytest.raises(ValueError, match="task_id"):
        validate_action_args(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 0}], "due": "2026-12-12"},
        )


def test_execute_action_tasks_reschedule_batch_dry_run_atomic_write_and_partial_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.brief.actions as actions_mod
    import tools.google_tasks_sync as gsync

    tasks_file = tmp_path / "tasks.json"
    initial_tasks = [
        {"id": 10, "title": "Pay water bill", "status": "pending", "due": "2026-12-01"},
        {"id": 11, "title": "Submit school form", "status": "pending", "due": "2026-12-02"},
        {"id": 12, "title": "Renew registration", "status": "pending", "due": "2026-12-03"},
    ]
    tasks_file.write_text(json.dumps(initial_tasks, indent=2), encoding="utf-8")
    before_bytes = tasks_file.read_bytes()

    def _forbid_sync(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("sync_tasks must not be called in dry-run or isolated tests")

    monkeypatch.setattr(gsync, "sync_tasks", _forbid_sync)

    # 1. Dry-run returns preview receipt without touching disk
    cfg_dry = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=tasks_file,
        dry_run=True,
    )
    dry_res = execute_action(
        "tasks.reschedule_batch",
        {
            "tasks": [{"task_id": 10}, {"title": "Submit school form", "due": "2026-12-13"}],
            "due": "2026-12-12",
        },
        cfg_dry,
    )
    assert dry_res["dry_run"] is True
    assert dry_res["action"] == "tasks.reschedule_batch"
    assert dry_res["rescheduled_count"] == 2
    assert dry_res["error_count"] == 0
    assert dry_res["errors"] == []
    assert dry_res["synced"] is False
    assert dry_res["rescheduled"][0]["due"] == "2026-12-12"
    assert dry_res["rescheduled"][1]["due"] == "2026-12-13"
    assert tasks_file.read_bytes() == before_bytes

    # 2. Unconfigured personal_tasks_path fails closed
    cfg_unconfigured = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=None,
        dry_run=False,
    )
    with pytest.raises(RuntimeError, match="personal_tasks_path is not configured"):
        execute_action(
            "tasks.reschedule_batch",
            {"tasks": [{"task_id": 10}], "due": "2026-12-12"},
            cfg_unconfigured,
        )

    # 3. Live batch updates multiple tasks in ONE atomic write and ONE sync call
    write_calls = 0
    orig_write = actions_mod._write_json_atomic

    def _counting_write(target_path: Path, payload: Any, **kwargs: Any) -> None:
        nonlocal write_calls
        write_calls += 1
        orig_write(target_path, payload, **kwargs)

    monkeypatch.setattr(actions_mod, "_write_json_atomic", _counting_write)

    sync_calls: list[bool] = []
    cfg_live = BriefConfig(
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        personal_tasks_path=tasks_file,
        dry_run=False,
    )
    client = LocalTasksWriteClient(
        cfg_live,
        sync_fn=lambda quiet=True: sync_calls.append(quiet) or {"ok": True},
        now_fn=lambda: 1796800000.0,
    )

    live_res = execute_action(
        "tasks.reschedule_batch",
        {
            "tasks": [
                {"task_id": 10},
                {"title": "submit school form"},
                {"task_id": 999},
                {"task_id": 12, "due": "2026-12-14"},
            ],
            "due": "2026-12-12",
        },
        cfg_live,
        api_client=client,
    )
    assert write_calls == 1
    assert sync_calls == [True]
    assert live_res["dry_run"] is False
    assert live_res["action"] == "tasks.reschedule_batch"
    assert live_res["rescheduled_count"] == 3
    assert live_res["error_count"] == 1
    assert live_res["synced"] is True
    assert live_res["errors"][0]["task_id"] == 999
    assert "999" in live_res["errors"][0]["error"]
    assert [r["task_id"] for r in live_res["rescheduled"]] == [10, 11, 12]
    assert [r["due"] for r in live_res["rescheduled"]] == ["2026-12-12", "2026-12-12", "2026-12-14"]

    disk_tasks = json.loads(tasks_file.read_text(encoding="utf-8"))
    assert [t["due"] for t in disk_tasks] == ["2026-12-12", "2026-12-12", "2026-12-14"]

    # 4. Batch where all items fail performs 0 writes and 0 syncs
    write_calls = 0
    sync_calls.clear()
    err_only = execute_action(
        "tasks.reschedule_batch",
        {"tasks": [{"task_id": 999}], "due": "2026-12-15"},
        cfg_live,
        api_client=client,
    )
    assert write_calls == 0
    assert sync_calls == []
    assert err_only["rescheduled_count"] == 0
    assert err_only["error_count"] == 1
    assert err_only["synced"] is False
