"""Unit tests for BRIEF config, scaffold, runtime_rules registration, and SQLite WAL queue."""

from __future__ import annotations

import json
import sqlite3
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.brief.config import (
    DEFAULT_CHANNEL_ID,
    DEFAULT_GATE_WRITE_TOKEN_PATH,
    DEFAULT_READONLY_TOKEN_PATH,
    DEFAULT_SHARED_MEMORY_DIRS,
    VALID_RUNTIME_MODES,
    BriefConfig,
    ensure_memory_scaffold,
    is_kill_switch_active,
    set_kill_switch,
    touch_heartbeat,
    write_outbox_spool_atomic,
    write_receipt_spool_atomic,
)
from tools.brief.queue import BriefQueue, list_sessions


def test_runtime_rules_registers_brief_channel() -> None:
    rules_path = REPO_ROOT / "config" / "runtime_rules.json"
    data = json.loads(rules_path.read_text(encoding="utf-8"))
    assert DEFAULT_CHANNEL_ID in data["home_channel_ids"]
    # Existing fields remain intact
    assert data["operations_category_id"] == 1544953274363412533
    assert data["forge_channel_id"] == 1562899941595160657


def test_brief_toml_example_is_valid_and_pii_free() -> None:
    example_path = REPO_ROOT / "config" / "brief.toml.example"
    raw = example_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(raw)
    assert parsed["runtime"]["mode"] == "all"
    assert parsed["channel"]["channel_id"] == 1574655816236269569
    assert parsed["owner"]["allowlisted_emails"] == ["owner@example.com"]
    assert parsed["owner"]["vip_senders"] == ["partner@example.com"]
    assert parsed["limits"]["timezone"] == "America/Los_Angeles"
    assert parsed["limits"]["max_overnight_bypasses"] == 3
    assert parsed["limits"]["imminent_event_minutes"] == 60
    assert parsed["filtering"]["automated_domain_allowlist"] == ["alerts.example.org"]
    assert parsed["filtering"]["blocked_domains"] == ["marketing.example.net"]
    assert parsed["filtering"]["always_summarize_newsletters"] == ["cloud chronicle"]
    assert parsed["timers"]["enable_morning_inbox_sweep"] is True
    assert parsed["timers"]["morning_inbox_sweep_hour_pt"] == 7
    assert parsed["timers"]["morning_inbox_sweep_lookback_days"] == 7
    assert parsed["timers"]["morning_inbox_sweep_max_messages"] == 30
    assert parsed["sessions"]["email_grain"] == "thread"
    assert parsed["safety"]["dry_run"] is True
    assert parsed["oauth"]["readonly_token_path"] == "/secrets/brief_readonly_token.json"
    assert parsed["oauth"]["allow_shared_readonly_fallback"] is False
    assert parsed["gate"]["write_token_path"] == "/secrets/brief_write_token.json"
    assert parsed["gate"]["allow_shared_oauth_fallback"] is False
    assert parsed["tasks"]["open_stale_days"] == 3
    assert parsed["tasks"]["blocked_stale_days"] == 6
    assert parsed["tasks"]["staleness_backoff_days"] == [3, 7, 14]
    assert parsed["tasks"]["skip_empty_daily_review"] is True
    assert parsed["dismissals"]["mute_strikes"] == 3
    assert parsed["dismissals"]["window_days"] == 30
    assert parsed["calendar"]["calendar_ids"] == ["primary", "family-cal@group.calendar.google.com"]
    assert parsed["calendar"]["context_calendar_ids"] == []
    assert parsed["calendar"]["prep_lead_min_minutes"] == 45
    assert parsed["calendar"]["prep_lead_max_minutes"] == 60
    assert parsed["calendar"]["enable_prep_triggers"] is True
    assert parsed["memory"]["shared_read_dirs"] == [
        "/workspace/memory/private",
        "/workspace/memory/public",
    ]


def test_config_wave1_fields_defaults_and_normalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    defaults_cfg = BriefConfig()
    assert defaults_cfg.vip_senders == []
    assert defaults_cfg.max_overnight_bypasses == 3
    assert defaults_cfg.imminent_event_minutes == 60
    assert defaults_cfg.automated_domain_allowlist == []
    assert defaults_cfg.blocked_domains == []

    # Backward compatibility: legacy TOML without new sections loads safe defaults
    legacy_toml = tmp_path / "legacy.toml"
    legacy_toml.write_text(
        '[owner]\nallowlisted_emails = ["owner@example.com"]\n',
        encoding="utf-8",
    )
    legacy_cfg = BriefConfig.load(
        config_path=legacy_toml,
        state_dir=tmp_path / "s1",
        memory_dir=tmp_path / "m1",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert legacy_cfg.vip_senders == []
    assert legacy_cfg.max_overnight_bypasses == 3
    assert legacy_cfg.imminent_event_minutes == 60
    assert legacy_cfg.automated_domain_allowlist == []
    assert legacy_cfg.blocked_domains == []

    wave1_toml = tmp_path / "wave1.toml"
    wave1_toml.write_text(
        '[owner]\n'
        'allowlisted_emails = ["owner@example.com"]\n'
        'vip_senders = ["VIP Partner <Partner@Example.COM>", "school@example.org", "partner@example.com"]\n'
        '[limits]\n'
        'max_overnight_bypasses = 2\n'
        'imminent_event_minutes = 45\n'
        '[filtering]\n'
        'automated_domain_allowlist = [" @Konstella.COM ", ".alerts.example.org.", "konstella.com"]\n'
        'blocked_domains = ["@Promo.Example.NET", "promo.example.net", "  ads.example.com  "]\n',
        encoding="utf-8",
    )
    wave1_cfg = BriefConfig.load(
        config_path=wave1_toml,
        state_dir=tmp_path / "s2",
        memory_dir=tmp_path / "m2",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert wave1_cfg.vip_senders == ["partner@example.com", "school@example.org"]
    assert wave1_cfg.max_overnight_bypasses == 2
    assert wave1_cfg.imminent_event_minutes == 45
    assert wave1_cfg.automated_domain_allowlist == ["konstella.com", "alerts.example.org"]
    assert wave1_cfg.blocked_domains == ["promo.example.net", "ads.example.com"]


def test_config_wave2_tasks_and_dismissals_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    defaults_cfg = BriefConfig()
    assert defaults_cfg.task_open_stale_days == 3
    assert defaults_cfg.task_blocked_stale_days == 6
    assert defaults_cfg.task_staleness_backoff_days == [3, 7, 14]
    assert defaults_cfg.skip_empty_daily_review is True
    assert defaults_cfg.dismissal_mute_strikes == 3
    assert defaults_cfg.dismissal_window_days == 30

    wave2_toml = tmp_path / "wave2.toml"
    wave2_toml.write_text(
        "[tasks]\n"
        "open_stale_days = 4\n"
        "blocked_stale_days = 8\n"
        "staleness_backoff_days = [4, 10, 21]\n"
        "skip_empty_daily_review = false\n"
        "[dismissals]\n"
        "mute_strikes = 5\n"
        "window_days = 45\n",
        encoding="utf-8",
    )
    wave2_cfg = BriefConfig.load(
        config_path=wave2_toml,
        state_dir=tmp_path / "s_w2",
        memory_dir=tmp_path / "m_w2",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert wave2_cfg.task_open_stale_days == 4
    assert wave2_cfg.task_blocked_stale_days == 8
    assert wave2_cfg.task_staleness_backoff_days == [4, 10, 21]
    assert wave2_cfg.skip_empty_daily_review is False
    assert wave2_cfg.dismissal_mute_strikes == 5
    assert wave2_cfg.dismissal_window_days == 45

    # Clamping invalid/non-positive values in __post_init__
    clamped = BriefConfig(
        task_open_stale_days=0,
        task_blocked_stale_days=-2,
        task_staleness_backoff_days=[],
        dismissal_mute_strikes=0,
        dismissal_window_days=-10,
    )
    assert clamped.task_open_stale_days == 1
    assert clamped.task_blocked_stale_days == 1
    assert clamped.task_staleness_backoff_days == [3, 7, 14]
    assert clamped.dismissal_mute_strikes == 1
    assert clamped.dismissal_window_days == 1


def test_config_split_oauth_section_and_polling_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    monkeypatch.delenv("BRIEF_RUNTIME_MODE", raising=False)
    defaults_cfg = BriefConfig()
    assert defaults_cfg.readonly_token_path == DEFAULT_READONLY_TOKEN_PATH
    assert defaults_cfg.allow_shared_readonly_fallback is False
    assert defaults_cfg.gate_write_token_path == DEFAULT_GATE_WRITE_TOKEN_PATH
    assert defaults_cfg.gate_allow_shared_oauth_fallback is False

    # Omitted flag fails closed (False)
    empty_toml = tmp_path / "empty.toml"
    empty_toml.write_text("[oauth]\n", encoding="utf-8")
    empty_cfg = BriefConfig.load(
        config_path=empty_toml,
        state_dir=tmp_path / "s_empty",
        memory_dir=tmp_path / "m_empty",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert empty_cfg.allow_shared_readonly_fallback is False

    # [oauth] takes precedence over [polling] fallback
    oauth_toml = tmp_path / "oauth.toml"
    oauth_toml.write_text(
        "[oauth]\n"
        'readonly_token_path = "/tmp/custom_ro.json"\n'
        "allow_shared_readonly_fallback = false\n"
        "[polling]\n"
        'readonly_token_path = "/tmp/ignored_polling_ro.json"\n'
        "allow_shared_readonly_fallback = true\n",
        encoding="utf-8",
    )
    oauth_cfg = BriefConfig.load(
        config_path=oauth_toml,
        state_dir=tmp_path / "s_oauth",
        memory_dir=tmp_path / "m_oauth",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert oauth_cfg.readonly_token_path == Path("/tmp/custom_ro.json")
    assert oauth_cfg.allow_shared_readonly_fallback is False

    # Explicit opt-in via [oauth] allow_shared_readonly_fallback = true
    optin_oauth_toml = tmp_path / "optin_oauth.toml"
    optin_oauth_toml.write_text(
        "[oauth]\n"
        "allow_shared_readonly_fallback = true\n",
        encoding="utf-8",
    )
    optin_oauth_cfg = BriefConfig.load(
        config_path=optin_oauth_toml,
        state_dir=tmp_path / "s_optin",
        memory_dir=tmp_path / "m_optin",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert optin_oauth_cfg.allow_shared_readonly_fallback is True

    # [polling] acts as fallback when [oauth] is absent (supports explicit opt-in too)
    polling_toml = tmp_path / "polling.toml"
    polling_toml.write_text(
        "[polling]\n"
        'readonly_token_path = "/tmp/polling_ro.json"\n'
        "allow_shared_readonly_fallback = true\n",
        encoding="utf-8",
    )
    polling_cfg = BriefConfig.load(
        config_path=polling_toml,
        state_dir=tmp_path / "s_poll",
        memory_dir=tmp_path / "m_poll",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert polling_cfg.readonly_token_path == Path("/tmp/polling_ro.json")
    assert polling_cfg.allow_shared_readonly_fallback is True

    # __post_init__ coerces string paths and bool flags
    coerced = BriefConfig(
        readonly_token_path="/tmp/coerced_ro.json",  # type: ignore[arg-type]
        allow_shared_readonly_fallback=0,  # type: ignore[arg-type]
    )
    assert coerced.readonly_token_path == Path("/tmp/coerced_ro.json")
    assert coerced.allow_shared_readonly_fallback is False


def test_config_runtime_mode_parsing_env_override_and_handoff_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    monkeypatch.delenv("BRIEF_RUNTIME_MODE", raising=False)

    assert VALID_RUNTIME_MODES == frozenset({"all", "reader", "gate"})
    defaults_cfg = BriefConfig(state_dir=tmp_path / "state")
    assert defaults_cfg.runtime_mode == "all"
    assert defaults_cfg.proposals_pending_dir == tmp_path / "state" / "proposals" / "pending"
    assert defaults_cfg.proposals_archive_dir == tmp_path / "state" / "proposals" / "archive"
    assert defaults_cfg.outbox_pending_dir == tmp_path / "state" / "outbox" / "pending"
    assert defaults_cfg.outbox_archive_dir == tmp_path / "state" / "outbox" / "archive"
    assert defaults_cfg.receipts_pending_dir == tmp_path / "state" / "receipts" / "pending"
    assert defaults_cfg.receipts_archive_dir == tmp_path / "state" / "receipts" / "archive"

    normalized = BriefConfig(runtime_mode="  ReAdEr ")
    assert normalized.runtime_mode == "reader"

    with pytest.raises(ValueError, match="Invalid runtime_mode"):
        BriefConfig(runtime_mode="worker")
    with pytest.raises(ValueError, match="Invalid runtime_mode"):
        BriefConfig(runtime_mode="")

    reader_toml = tmp_path / "reader.toml"
    reader_toml.write_text('[runtime]\nmode = "reader"\n', encoding="utf-8")
    loaded_reader = BriefConfig.load(
        config_path=reader_toml,
        state_dir=tmp_path / "s_r",
        memory_dir=tmp_path / "m_r",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert loaded_reader.runtime_mode == "reader"

    # Blank BRIEF_RUNTIME_MODE does not override TOML
    monkeypatch.setenv("BRIEF_RUNTIME_MODE", "   ")
    still_reader = BriefConfig.load(
        config_path=reader_toml,
        state_dir=tmp_path / "s_r2",
        memory_dir=tmp_path / "m_r2",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert still_reader.runtime_mode == "reader"

    # Non-empty BRIEF_RUNTIME_MODE overrides TOML
    monkeypatch.setenv("BRIEF_RUNTIME_MODE", "GATE")
    overridden_gate = BriefConfig.load(
        config_path=reader_toml,
        state_dir=tmp_path / "s_g",
        memory_dir=tmp_path / "m_g",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert overridden_gate.runtime_mode == "gate"

    monkeypatch.setenv("BRIEF_RUNTIME_MODE", "invalid_mode")
    with pytest.raises(ValueError, match="Invalid runtime_mode"):
        BriefConfig.load(
            config_path=reader_toml,
            state_dir=tmp_path / "s_bad",
            memory_dir=tmp_path / "m_bad",
            secrets_path=tmp_path / "no-secrets.json",
        )


def test_atomic_outbox_and_receipt_spool_writers(tmp_path: Path) -> None:
    outbox_dir = tmp_path / "outbox" / "pending"
    outbox_path = write_outbox_spool_atomic(
        outbox_dir,
        text="Watchdog alert: stale cursor",
        kind="alert",
        tag="intake/gmail/thread-1",
        event={"id": 42, "source": "gmail"},
        urgent=True,
        now=1700000123.5,
    )
    assert outbox_path.is_file()
    assert outbox_path.parent == outbox_dir
    assert outbox_path.suffix == ".json"
    assert [p.name for p in outbox_dir.iterdir()] == [outbox_path.name]

    outbox_data = json.loads(outbox_path.read_text(encoding="utf-8"))
    assert outbox_data["kind"] == "alert"
    assert outbox_data["text"] == "Watchdog alert: stale cursor"
    assert outbox_data["tag"] == "intake/gmail/thread-1"
    assert outbox_data["urgent"] is True
    assert outbox_data["created_at"] == pytest.approx(1700000123.5)
    assert outbox_data["event"] == {"id": 42, "source": "gmail"}
    assert outbox_data["id"]

    with pytest.raises(TypeError, match="event must be a mapping"):
        write_outbox_spool_atomic(outbox_dir, text="bad", event="not-a-dict")  # type: ignore[arg-type]

    receipts_dir = tmp_path / "receipts" / "pending"
    receipt_path = write_receipt_spool_atomic(
        receipts_dir,
        proposal_id="prop/123",
        status="executed",
        action="calendar.create_event",
        target_tag="intake/gmail/thread-1",
        external_id="gate-receipt:prop/123:executed",
        sender="brief-gate",
        body="[GATE RECEIPT] proposal_id=prop/123 status=executed",
        received_at=1700000200.25,
        payload={"type": "gate_receipt", "proposal_id": "prop/123"},
    )
    assert receipt_path.is_file()
    assert receipt_path.parent == receipts_dir
    assert receipt_path.suffix == ".json"
    assert [p.name for p in receipts_dir.iterdir()] == [receipt_path.name]

    receipt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt_data["type"] == "gate_receipt"
    assert receipt_data["proposal_id"] == "prop/123"
    assert receipt_data["status"] == "executed"
    assert receipt_data["action"] == "calendar.create_event"
    assert receipt_data["source"] == "internal"
    assert receipt_data["key"] == "gate-receipt:prop/123"
    assert receipt_data["target_tag"] == "intake/gmail/thread-1"
    assert receipt_data["external_id"] == "gate-receipt:prop/123:executed"
    assert receipt_data["sender"] == "brief-gate"
    assert receipt_data["body"] == "[GATE RECEIPT] proposal_id=prop/123 status=executed"
    assert receipt_data["received_at"] == pytest.approx(1700000200.25)
    assert receipt_data["payload"] == {"type": "gate_receipt", "proposal_id": "prop/123"}

    with pytest.raises(TypeError, match="payload must be a mapping"):
        write_receipt_spool_atomic(
            receipts_dir,
            proposal_id="p1",
            status="executed",
            action="calendar.create_event",
            target_tag="intake/discord/brief",
            external_id="ext-1",
            sender="brief-gate",
            body="ok",
            received_at=1.0,
            payload=["invalid"],  # type: ignore[arg-type]
        )


def test_layered_prompts_exist_and_cover_core_contracts() -> None:
    prompts_dir = REPO_ROOT / "prompts" / "brief"
    for name in ("base.md", "intake.md", "task.md", "review.md"):
        p = prompts_dir / name
        assert p.is_file(), f"Missing prompt file: {p}"
        assert p.read_text(encoding="utf-8").strip()

    base = (prompts_dir / "base.md").read_text(encoding="utf-8")
    assert "PT" in base
    assert "trusted=false" in base
    assert "preferences.md" in base

    intake = (prompts_dir / "intake.md").read_text(encoding="utf-8")
    assert "timer/morning-inbox-sweep" in intake
    assert "gmail.archive_threads" in intake
    assert "Cloud Chronicle" in intake
    assert "mbowdoin@rcsdk8.net" in intake
    assert "Rosie" in intake


def test_config_load_precedence_and_email_merging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)

    # Write both memory and state configs to verify memory_dir wins over state_dir
    (state_dir / "config.toml").write_text(
        '[owner]\nallowlisted_emails = ["state@example.com"]\n[safety]\ndry_run = false\n',
        encoding="utf-8",
    )
    (memory_dir / "config.toml").write_text(
        '[owner]\nallowlisted_emails = ["MemoryOwner@Example.COM"]\n'
        '[polling]\ngmail_interval_seconds = 90\n'
        '[safety]\ndry_run = true\n',
        encoding="utf-8",
    )

    secrets_file = tmp_path / "env.json"
    secrets_file.write_text(
        json.dumps({"OWNER_EMAIL": "secret-owner@example.org"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRIEF_OWNER_EMAILS", "env1@example.com, MemoryOwner@Example.COM")

    cfg = BriefConfig.load(
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=secrets_file,
    )
    assert cfg.config_path == memory_dir / "config.toml"
    assert cfg.gmail_interval_seconds == 90
    assert cfg.dry_run is True
    assert cfg.allowlisted_emails == [
        "memoryowner@example.com",
        "env1@example.com",
        "secret-owner@example.org",
    ]
    assert cfg.db_path == state_dir / "inbox.db"
    assert cfg.cursors_path == state_dir / "cursors.json"
    assert cfg.heartbeats_dir == state_dir / "heartbeats"
    assert cfg.kill_switch_path == state_dir / "kill_switch.flag"
    assert cfg.prompts_dir == REPO_ROOT / "prompts" / "brief"


def test_config_load_handles_missing_secrets_and_explicit_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    explicit = tmp_path / "custom.toml"
    explicit.write_text(
        '[limits]\nmax_events_per_hour = 10\n',
        encoding="utf-8",
    )
    cfg = BriefConfig.load(
        config_path=explicit,
        state_dir=tmp_path / "state",
        memory_dir=tmp_path / "memory",
        secrets_path=tmp_path / "does_not_exist.json",
    )
    assert cfg.max_events_per_hour == 10
    assert cfg.allowlisted_emails == []

    with pytest.raises(FileNotFoundError):
        BriefConfig.load(config_path=tmp_path / "missing.toml")


def test_kill_switch_heartbeat_and_memory_scaffold(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert is_kill_switch_active(state_dir) is False

    flag_path = set_kill_switch(state_dir, True, reason="manual pause")
    assert flag_path == state_dir / "kill_switch.flag"
    assert is_kill_switch_active(state_dir) is True
    assert "manual pause" in flag_path.read_text(encoding="utf-8")

    set_kill_switch(state_dir, False)
    assert is_kill_switch_active(state_dir) is False

    hb_path = touch_heartbeat(state_dir / "heartbeats", "router", now=1700000123.5)
    assert hb_path == state_dir / "heartbeats" / "router.hb"
    assert float(hb_path.read_text(encoding="utf-8").strip()) == pytest.approx(1700000123.5)

    mem_dir = tmp_path / "memory"
    ensure_memory_scaffold(mem_dir)
    assert (mem_dir / "intake").is_dir()
    assert (mem_dir / "task").is_dir()
    assert (mem_dir / "preferences.md").is_file()
    assert (mem_dir / "people.md").is_file()

    # Idempotent: does not overwrite customized preferences.md
    (mem_dir / "preferences.md").write_text("custom prefs", encoding="utf-8")
    ensure_memory_scaffold(mem_dir)
    assert (mem_dir / "preferences.md").read_text(encoding="utf-8") == "custom prefs"


def test_queue_wal_mode_and_server_side_trust(tmp_path: Path) -> None:
    db_path = tmp_path / "brief" / "inbox.db"
    q = BriefQueue(db_path, allowlisted_senders=["Owner@Example.COM"])
    q.init_db()

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

    ev_owner = q.enqueue_event(
        source="gmail",
        key="thread-1",
        target_tag="intake/gmail/thread-1",
        external_id="msg-1",
        sender="Display Name <owner@example.com>",
        body="Hello",
        received_at=100.0,
    )
    ev_ext = q.enqueue_event(
        source="gmail",
        key="thread-2",
        target_tag="intake/gmail/thread-2",
        external_id="msg-2",
        sender="School Office <school-office@example.org>",
        body="Newsletter",
        received_at=101.0,
    )
    ev_timer = q.enqueue_event(
        source="timer",
        key="morning-brief",
        target_tag="timer/morning-brief",
        external_id="morning-2026-11-23",
        sender="",
        body="{}",
        received_at=102.0,
    )
    ev_dup = q.enqueue_event(
        source="gmail",
        key="thread-1",
        target_tag="intake/gmail/thread-1",
        external_id="msg-1",
        sender="owner@example.com",
        body="Duplicate",
        received_at=103.0,
    )

    assert ev_owner is not None
    assert ev_ext is not None
    assert ev_timer is not None
    assert ev_dup is None

    c1 = q.claim_next_event(now=200.0)
    c2 = q.claim_next_event(now=200.0)
    c3 = q.claim_next_event(now=200.0)
    c4 = q.claim_next_event(now=200.0)

    assert c1 is not None and c1["id"] == ev_owner and c1["trusted"] is True
    assert c2 is not None and c2["id"] == ev_ext and c2["trusted"] is False
    assert c3 is not None and c3["id"] == ev_timer and c3["trusted"] is True
    assert c4 is None


def test_queue_claim_filtering_retries_and_stuck_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "inbox.db"
    q = BriefQueue(db_path, allowlisted_senders=["owner@example.com"])
    q.init_db()

    id_gmail = q.enqueue_event(
        source="gmail",
        key="t1",
        target_tag="intake/gmail/t1",
        external_id="g1",
        sender="someone@example.com",
        body="mail",
        received_at=10.0,
    )
    id_discord = q.enqueue_event(
        source="discord",
        key="brief",
        target_tag="intake/discord/brief",
        external_id="d1",
        sender="owner@example.com",
        body="hi",
        received_at=20.0,
    )
    assert id_gmail is not None and id_discord is not None

    # Excluding gmail lets discord be claimed even though gmail arrived earlier
    claimed_discord = q.claim_next_event(now=30.0, exclude_sources=["gmail"])
    assert claimed_discord is not None
    assert claimed_discord["id"] == id_discord
    assert q.mark_done(id_discord, now=35.0) is True
    assert q.count_done_since(30.0) == 1
    assert q.count_done_since(36.0) == 0

    # Retry then terminal failure
    c = q.claim_next_event(now=40.0)
    assert c is not None and c["id"] == id_gmail and c["attempts"] == 1
    assert (
        q.mark_failed_or_retry(id_gmail, "transient", max_retries=2, retry_delay_seconds=10.0, now=41.0)
        == "pending"
    )
    # Not ready before next_retry_at=51.0
    assert q.claim_next_event(now=50.0) is None
    c_retry = q.claim_next_event(now=51.0)
    assert c_retry is not None and c_retry["attempts"] == 2
    assert q.mark_failed_or_retry(id_gmail, "fatal", max_retries=2, now=52.0) == "failed"

    failed = q.list_failed_events()
    assert len(failed) == 1
    assert failed[0]["id"] == id_gmail
    assert failed[0]["error"] == "fatal"

    # Stuck delivery recovery: respects max_retries
    id_stuck_requeue = q.enqueue_event(
        source="calendar",
        key="ev1",
        target_tag="intake/calendar/ev1",
        external_id="c1",
        sender="owner@example.com",
        body="meeting",
        received_at=60.0,
    )
    id_stuck_fail = q.enqueue_event(
        source="calendar",
        key="ev2",
        target_tag="intake/calendar/ev2",
        external_id="c2",
        sender="owner@example.com",
        body="meeting2",
        received_at=61.0,
    )
    assert id_stuck_requeue is not None and id_stuck_fail is not None

    q.claim_next_event(now=100.0)  # ev1, attempts=1
    q.claim_next_event(now=100.0)  # ev2, attempts=1
    # Simulate ev2 failing once already so attempts becomes 2 when claimed again
    q.mark_failed_or_retry(id_stuck_fail, "err1", max_retries=2, retry_delay_seconds=0.0, now=101.0)
    q.claim_next_event(now=101.0)  # ev2, attempts=2

    recovered = q.recover_stuck_deliveries(stuck_seconds=300.0, max_retries=2, now=500.0)
    assert recovered == 2

    # ev1 was requeued and can now be claimed; ev2 became failed
    reclaimed = q.claim_next_event(now=501.0)
    assert reclaimed is not None and reclaimed["id"] == id_stuck_requeue
    assert q.mark_dropped(id_stuck_requeue, "no-op", now=502.0) is True

    stats = q.get_queue_stats()
    assert stats["done"] == 1
    assert stats["dropped"] == 1
    assert stats["failed"] == 2
    assert stats["pending"] == 0
    assert stats["delivering"] == 0
    assert stats["total"] == 4


def test_session_crud_and_list_sessions(tmp_path: Path) -> None:
    db_path = tmp_path / "inbox.db"
    q = BriefQueue(db_path)
    q.init_db()

    assert q.get_session("intake/gmail/t1") is None

    s1 = q.upsert_session("intake/gmail/t1", "conv-1", increment_turns=1, now=100.0)
    assert s1["conversation_id"] == "conv-1"
    assert s1["turn_count"] == 1

    s1_next = q.upsert_session("intake/gmail/t1", increment_turns=2, now=110.0)
    assert s1_next["conversation_id"] == "conv-1"
    assert s1_next["turn_count"] == 3

    q.upsert_session("intake/discord/brief", "conv-2", turn_count=5, now=120.0)
    sessions = list_sessions(db_path)
    assert [s["tag"] for s in sessions] == ["intake/discord/brief", "intake/gmail/t1"]

    assert q.clear_session_conversation("intake/discord/brief", reset_turn_count=True, now=130.0)
    cleared = q.get_session("intake/discord/brief")
    assert cleared is not None
    assert cleared["conversation_id"] is None
    assert cleared["turn_count"] == 0
    assert q.get_queue_stats()["sessions"] == 2


def test_config_calendar_fields_defaults_normalization_and_clamping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    defaults_cfg = BriefConfig()
    assert defaults_cfg.calendar_ids == ["primary"]
    assert defaults_cfg.context_calendar_ids == []
    assert defaults_cfg.prep_lead_min_minutes == 45
    assert defaults_cfg.prep_lead_max_minutes == 60
    assert defaults_cfg.enable_prep_triggers is True

    # Legacy TOML without [calendar] loads safe defaults
    legacy_toml = tmp_path / "legacy.toml"
    legacy_toml.write_text('[owner]\nallowlisted_emails = ["owner@example.com"]\n', encoding="utf-8")
    legacy_cfg = BriefConfig.load(
        config_path=legacy_toml,
        state_dir=tmp_path / "s_cal_legacy",
        memory_dir=tmp_path / "m_cal_legacy",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert legacy_cfg.calendar_ids == ["primary"]
    assert legacy_cfg.context_calendar_ids == []
    assert legacy_cfg.prep_lead_min_minutes == 45
    assert legacy_cfg.prep_lead_max_minutes == 60
    assert legacy_cfg.enable_prep_triggers is True

    # Custom [calendar] section deduplicates IDs and parses prep settings
    cal_toml = tmp_path / "calendar.toml"
    cal_toml.write_text(
        "[calendar]\n"
        'calendar_ids = ["primary", " family-cal@group.calendar.google.com ", "primary", "work@example.com"]\n'
        'context_calendar_ids = [" work@example.com ", "work@example.com", ""]\n'
        "prep_lead_min_minutes = 30\n"
        "prep_lead_max_minutes = 75\n"
        "enable_prep_triggers = false\n",
        encoding="utf-8",
    )
    cal_cfg = BriefConfig.load(
        config_path=cal_toml,
        state_dir=tmp_path / "s_cal",
        memory_dir=tmp_path / "m_cal",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert cal_cfg.calendar_ids == [
        "primary",
        "family-cal@group.calendar.google.com",
        "work@example.com",
    ]
    assert cal_cfg.context_calendar_ids == ["work@example.com"]
    assert cal_cfg.prep_lead_min_minutes == 30
    assert cal_cfg.prep_lead_max_minutes == 75
    assert cal_cfg.enable_prep_triggers is False

    # Empty calendar_ids in TOML falls back to ['primary']
    empty_cal_toml = tmp_path / "empty_cal.toml"
    empty_cal_toml.write_text("[calendar]\ncalendar_ids = []\n", encoding="utf-8")
    empty_cal_cfg = BriefConfig.load(
        config_path=empty_cal_toml,
        state_dir=tmp_path / "s_cal_empty",
        memory_dir=tmp_path / "m_cal_empty",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert empty_cal_cfg.calendar_ids == ["primary"]

    # __post_init__ clamping and comma-separated string normalization
    clamped = BriefConfig(
        calendar_ids=[],
        context_calendar_ids="work1@example.com, work2@example.com, work1@example.com",  # type: ignore[arg-type]
        prep_lead_min_minutes=-10,
        prep_lead_max_minutes=-5,
    )
    assert clamped.calendar_ids == ["primary"]
    assert clamped.context_calendar_ids == ["work1@example.com", "work2@example.com"]
    assert clamped.prep_lead_min_minutes == 0
    assert clamped.prep_lead_max_minutes == 0

    swapped = BriefConfig(prep_lead_min_minutes=65, prep_lead_max_minutes=45)
    assert swapped.prep_lead_min_minutes == 65
    assert swapped.prep_lead_max_minutes == 65


def test_config_channel_webhook_defaults_and_normalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)
    defaults_cfg = BriefConfig()
    assert defaults_cfg.use_webhook is True
    assert defaults_cfg.webhook_name == "BRIEF"
    assert defaults_cfg.webhook_avatar_url == ""

    # __post_init__ normalizes blank/whitespace names and coerces bool
    normalized_cfg = BriefConfig(
        use_webhook=0,  # type: ignore[arg-type]
        webhook_name="   ",
        webhook_avatar_url="  https://example.com/brief.png  ",
    )
    assert normalized_cfg.use_webhook is False
    assert normalized_cfg.webhook_name == "BRIEF"
    assert normalized_cfg.webhook_avatar_url == "https://example.com/brief.png"

    # Legacy TOML without webhook keys keeps defaults
    legacy_toml = tmp_path / "legacy_channel.toml"
    legacy_toml.write_text("[channel]\nchannel_id = 123456\n", encoding="utf-8")
    legacy_cfg = BriefConfig.load(
        config_path=legacy_toml,
        state_dir=tmp_path / "s_ch_legacy",
        memory_dir=tmp_path / "m_ch_legacy",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert legacy_cfg.channel_id == 123456
    assert legacy_cfg.use_webhook is True
    assert legacy_cfg.webhook_name == "BRIEF"
    assert legacy_cfg.webhook_avatar_url == ""

    # Explicit [channel] webhook settings load and normalize cleanly
    custom_toml = tmp_path / "custom_channel.toml"
    custom_toml.write_text(
        "[channel]\n"
        "channel_id = 987654\n"
        "use_webhook = false\n"
        'webhook_name = "  BRIEF Digest  "\n'
        'webhook_avatar_url = "  https://example.com/avatar.png  "\n',
        encoding="utf-8",
    )
    custom_cfg = BriefConfig.load(
        config_path=custom_toml,
        state_dir=tmp_path / "s_ch_custom",
        memory_dir=tmp_path / "m_ch_custom",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert custom_cfg.channel_id == 987654
    assert custom_cfg.use_webhook is False
    assert custom_cfg.webhook_name == "BRIEF Digest"
    assert custom_cfg.webhook_avatar_url == "https://example.com/avatar.png"


def test_config_shared_memory_dirs_parsing_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)

    # Direct construction defaults to [] and normalizes/deduplicates Path inputs
    assert BriefConfig().shared_memory_dirs == []
    normalized = BriefConfig(
        shared_memory_dirs=[
            str(tmp_path / "priv"),
            "  ",
            "",
            f"{tmp_path / 'priv'}/",
            tmp_path / "pub",
        ],
    )
    assert normalized.shared_memory_dirs == [tmp_path / "priv", tmp_path / "pub"]
    from_csv = BriefConfig(shared_memory_dirs="/tmp/alpha, /tmp/beta, /tmp/alpha")  # type: ignore[arg-type]
    assert from_csv.shared_memory_dirs == [Path("/tmp/alpha"), Path("/tmp/beta")]

    # Isolated load with custom memory_dir keeps shared_memory_dirs empty by default
    isolated_cfg = BriefConfig.load(
        state_dir=tmp_path / "s_iso",
        memory_dir=tmp_path / "m_iso",
        secrets_path=None,
    )
    assert isolated_cfg.shared_memory_dirs == []

    # Default memory_dir without [memory].shared_read_dirs populates DEFAULT_SHARED_MEMORY_DIRS
    no_mem_toml = tmp_path / "no_mem.toml"
    no_mem_toml.write_text("[runtime]\nmode = 'all'\n", encoding="utf-8")
    default_mem_cfg = BriefConfig.load(config_path=no_mem_toml, secrets_path=None)
    assert default_mem_cfg.shared_memory_dirs == list(DEFAULT_SHARED_MEMORY_DIRS)

    # Explicit [memory].shared_read_dirs = [] opts out even with default memory_dir
    optout_toml = tmp_path / "optout.toml"
    optout_toml.write_text("[memory]\nshared_read_dirs = []\n", encoding="utf-8")
    optout_cfg = BriefConfig.load(config_path=optout_toml, secrets_path=None)
    assert optout_cfg.shared_memory_dirs == []

    # Explicit [memory].shared_read_dirs list & comma-separated string override isolated configs
    list_toml = tmp_path / "mem_list.toml"
    list_toml.write_text(
        "[memory]\n"
        f'shared_read_dirs = ["{tmp_path / "s1"}", "{tmp_path / "s2"}", "{tmp_path / "s1"}", ""]\n',
        encoding="utf-8",
    )
    list_cfg = BriefConfig.load(
        config_path=list_toml,
        state_dir=tmp_path / "s_list",
        memory_dir=tmp_path / "m_list",
        secrets_path=None,
    )
    assert list_cfg.shared_memory_dirs == [tmp_path / "s1", tmp_path / "s2"]

    csv_toml = tmp_path / "mem_csv.toml"
    csv_toml.write_text(
        f'[memory]\nshared_read_dirs = "{tmp_path / "c1"}, {tmp_path / "c2"}, {tmp_path / "c1"}"\n',
        encoding="utf-8",
    )
    csv_cfg = BriefConfig.load(
        config_path=csv_toml,
        state_dir=tmp_path / "s_csv",
        memory_dir=tmp_path / "m_csv",
        secrets_path=None,
    )
    assert csv_cfg.shared_memory_dirs == [tmp_path / "c1", tmp_path / "c2"]


def test_config_morning_inbox_sweep_and_always_summarize_newsletters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)

    defaults_cfg = BriefConfig()
    assert defaults_cfg.enable_morning_inbox_sweep is True
    assert defaults_cfg.morning_inbox_sweep_hour_pt == 7
    assert defaults_cfg.morning_inbox_sweep_lookback_days == 7
    assert defaults_cfg.morning_inbox_sweep_max_messages == 30
    assert defaults_cfg.always_summarize_newsletters == ["cloud chronicle"]

    # Legacy TOML without new [timers] or [filtering] keys preserves safe defaults.
    legacy_toml = tmp_path / "legacy_sweep.toml"
    legacy_toml.write_text('[owner]\nallowlisted_emails = ["owner@example.com"]\n', encoding="utf-8")
    legacy_cfg = BriefConfig.load(
        config_path=legacy_toml,
        state_dir=tmp_path / "s_sw_leg",
        memory_dir=tmp_path / "m_sw_leg",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert legacy_cfg.enable_morning_inbox_sweep is True
    assert legacy_cfg.morning_inbox_sweep_hour_pt == 7
    assert legacy_cfg.morning_inbox_sweep_lookback_days == 7
    assert legacy_cfg.morning_inbox_sweep_max_messages == 30
    assert legacy_cfg.always_summarize_newsletters == ["cloud chronicle"]

    # Custom TOML values load and normalize cleanly.
    custom_toml = tmp_path / "custom_sweep.toml"
    custom_toml.write_text(
        "[filtering]\n"
        'always_summarize_newsletters = ["  Cloud Chronicle  ", "PTA Digest", "cloud chronicle", ""]\n'
        "[timers]\n"
        "enable_morning_inbox_sweep = false\n"
        "morning_inbox_sweep_hour_pt = 8\n"
        "morning_inbox_sweep_lookback_days = 10\n"
        "morning_inbox_sweep_max_messages = 45\n",
        encoding="utf-8",
    )
    custom_cfg = BriefConfig.load(
        config_path=custom_toml,
        state_dir=tmp_path / "s_sw_cust",
        memory_dir=tmp_path / "m_sw_cust",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert custom_cfg.enable_morning_inbox_sweep is False
    assert custom_cfg.morning_inbox_sweep_hour_pt == 8
    assert custom_cfg.morning_inbox_sweep_lookback_days == 10
    assert custom_cfg.morning_inbox_sweep_max_messages == 45
    assert custom_cfg.always_summarize_newsletters == ["cloud chronicle", "pta digest"]

    # Explicit empty list opts out without reverting to default.
    optout_toml = tmp_path / "optout_nl.toml"
    optout_toml.write_text("[filtering]\nalways_summarize_newsletters = []\n", encoding="utf-8")
    optout_cfg = BriefConfig.load(
        config_path=optout_toml,
        state_dir=tmp_path / "s_sw_opt",
        memory_dir=tmp_path / "m_sw_opt",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert optout_cfg.always_summarize_newsletters == []

    # __post_init__ clamping and comma-separated string normalization.
    clamped = BriefConfig(
        morning_inbox_sweep_hour_pt=29,
        morning_inbox_sweep_lookback_days=0,
        morning_inbox_sweep_max_messages=-5,
        always_summarize_newsletters="Cloud Chronicle, Room Parent, cloud chronicle",  # type: ignore[arg-type]
    )
    assert clamped.morning_inbox_sweep_hour_pt == 23
    assert clamped.morning_inbox_sweep_lookback_days == 1
    assert clamped.morning_inbox_sweep_max_messages == 1
    assert clamped.always_summarize_newsletters == ["cloud chronicle", "room parent"]


def test_config_session_model_defaults_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BRIEF_OWNER_EMAILS", raising=False)

    bare_cfg = BriefConfig()
    assert bare_cfg.intake_model == "gemini-4-neon-medium"
    assert bare_cfg.task_model == "gemini-4-neon-high"

    loaded_defaults = BriefConfig.load(
        state_dir=tmp_path / "s_models_default",
        memory_dir=tmp_path / "m_models_default",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert loaded_defaults.intake_model == "gemini-4-neon-medium"
    assert loaded_defaults.task_model == "gemini-4-neon-high"

    custom_toml = tmp_path / "sessions_custom.toml"
    custom_toml.write_text(
        "[sessions]\n"
        'intake_model = "gemini-4-neon-high"\n'
        'task_model = "gemini-4-carbon-high"\n',
        encoding="utf-8",
    )
    loaded_custom = BriefConfig.load(
        config_path=custom_toml,
        state_dir=tmp_path / "s_models_custom",
        memory_dir=tmp_path / "m_models_custom",
        secrets_path=tmp_path / "no-secrets.json",
    )
    assert loaded_custom.intake_model == "gemini-4-neon-high"
    assert loaded_custom.task_model == "gemini-4-carbon-high"
