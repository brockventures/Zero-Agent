"""Configuration, path resolution, kill switch, heartbeat, and memory scaffold for BRIEF."""

from __future__ import annotations

import json
import os
import re
import time
import tomllib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.utils import parseaddr
from pathlib import Path
from typing import Any

DEFAULT_CHANNEL_ID = 1574655816236269569
DEFAULT_STATE_DIR = Path("/workspace/data/brief")
DEFAULT_MEMORY_DIR = Path("/workspace/memory/private/brief")
DEFAULT_SHARED_MEMORY_DIRS: tuple[Path, ...] = (
    Path("/workspace/memory/private"),
    Path("/workspace/memory/public"),
)
DEFAULT_SECRETS_PATH = Path("/secrets/env.json")
DEFAULT_READONLY_TOKEN_PATH = Path("/secrets/brief_readonly_token.json")
DEFAULT_GATE_WRITE_TOKEN_PATH = Path("/secrets/brief_write_token.json")
DEFAULT_PERSONAL_TASKS_PATH = Path("/workspace/data/tasks.json")
DEFAULT_REMINDERS_PATH = Path("/workspace/data/reminders.json")
DEFAULT_BIRTHDAYS_CSV_PATH = Path("/workspace/data/google_contacts_birthdays.csv")
DEFAULT_FRIENDS_CSV_PATH = Path("/workspace/data/friends_and_family_master.csv")
DEFAULT_FRIENDS_MD_PATH = Path("/workspace/memory/private/private_friends_and_family.md")
DEFAULT_MARKETING_PROTECTED_SENDERS: tuple[str, ...] = (
    "roy cloud",
    "konstella",
    "famly",
    "powerschool",
    "homeroom",
)
DEFAULT_ALWAYS_SUMMARIZE_NEWSLETTERS: tuple[str, ...] = ("cloud chronicle",)
DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts" / "brief"
VALID_RUNTIME_MODES = frozenset({"all", "reader", "gate"})
_SAFE_SPOOL_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _normalize_email(value: str) -> str:
    _, addr = parseaddr(str(value or "").strip())
    candidate = addr.strip().lower()
    if "@" in candidate:
        return candidate
    raw = str(value or "").strip().lower()
    return raw if "@" in raw else ""


def _parse_email_list(raw: Any) -> list[str]:
    if not raw:
        return []
    items: list[str]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        normalized = _normalize_email(item)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _merge_unique_emails(*groups: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for email_addr in group:
            normalized = _normalize_email(email_addr)
            if normalized and normalized not in seen:
                seen.add(normalized)
                merged.append(normalized)
    return merged


def _normalize_domain(value: str) -> str:
    candidate = str(value or "").strip().lower()
    if "@" in candidate:
        candidate = candidate.rsplit("@", 1)[-1]
    candidate = candidate.strip().lstrip("@.").rstrip(".")
    if not candidate or any(ch.isspace() for ch in candidate):
        return ""
    return candidate


def _parse_domain_list(raw: Any) -> list[str]:
    if not raw:
        return []
    items: list[str]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        normalized = _normalize_domain(item)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _merge_unique_domains(*groups: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for domain in group:
            normalized = _normalize_domain(domain)
            if normalized and normalized not in seen:
                seen.add(normalized)
                merged.append(normalized)
    return merged


def _parse_backoff_days(raw: Any) -> list[int]:
    if raw is None:
        return [3, 7, 14]
    items: list[Any]
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return [3, 7, 14]

    parsed: list[int] = []
    for item in items:
        try:
            val = max(1, int(item))
        except (TypeError, ValueError):
            continue
        parsed.append(val)
    return parsed or [3, 7, 14]


def _parse_calendar_id_list(raw: Any) -> list[str]:
    if not raw:
        return []
    items: list[str]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        return []

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = str(item or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _parse_normalized_terms(raw: Any, default: tuple[str, ...] | list[str]) -> list[str]:
    if raw is None:
        return list(default)
    items: list[str]
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = [str(item) for item in raw]
    else:
        return list(default)

    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        cleaned = " ".join(str(item or "").split()).strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _parse_protected_senders(raw: Any) -> list[str]:
    return _parse_normalized_terms(raw, DEFAULT_MARKETING_PROTECTED_SENDERS)


def _parse_always_summarize_newsletters(raw: Any) -> list[str]:
    return _parse_normalized_terms(raw, DEFAULT_ALWAYS_SUMMARIZE_NEWSLETTERS)


def _parse_path_list(raw: Any) -> list[Path]:
    if not raw:
        return []
    items: list[Any]
    if isinstance(raw, Path):
        items = [raw]
    elif isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        return []

    seen: set[Path] = set()
    result: list[Path] = []
    for item in items:
        if item is None:
            continue
        cleaned = str(item).strip()
        if not cleaned:
            continue
        path = Path(cleaned)
        if path not in seen:
            seen.add(path)
            result.append(path)
    return result


def _resolve_optional_path(
    primary_section: Mapping[str, Any],
    fallback_section: Mapping[str, Any],
    key: str,
    default_path: Path,
    *,
    is_isolated: bool,
) -> Path | None:
    if key in primary_section:
        raw = str(primary_section.get(key) or "").strip()
        return Path(raw) if raw else None
    if key in fallback_section:
        raw = str(fallback_section.get(key) or "").strip()
        return Path(raw) if raw else None
    return None if is_isolated else default_path


def _load_secrets_owner_emails(secrets_path: Path | None) -> list[str]:
    if secrets_path is None or not secrets_path.exists():
        return []
    try:
        payload = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []

    collected: list[str] = []
    for key in ("BRIEF_OWNER_EMAILS", "OWNER_EMAIL", "GMAIL_USER"):
        if key in payload:
            collected.extend(_parse_email_list(payload[key]))
    return collected


@dataclass
class BriefConfig:
    """Runtime configuration for BRIEF."""

    # [runtime]
    runtime_mode: str = "all"

    # [channel]
    channel_id: int = DEFAULT_CHANNEL_ID
    use_webhook: bool = True
    webhook_name: str = "BRIEF"
    webhook_avatar_url: str = ""

    # [owner]
    allowlisted_emails: list[str] = field(default_factory=list)
    vip_senders: list[str] = field(default_factory=list)

    # [polling]
    gmail_interval_seconds: int = 120
    calendar_interval_seconds: int = 300
    router_interval_seconds: int = 15

    # [limits]
    max_events_per_hour: int = 30
    max_proactive_messages_per_day: int = 0
    max_overnight_bypasses: int = 3
    imminent_event_minutes: int = 60
    quiet_hours_start: str = "22:00"
    quiet_hours_end: str = "07:00"
    timezone: str = "America/Los_Angeles"

    # [filtering]
    automated_domain_allowlist: list[str] = field(default_factory=list)
    blocked_domains: list[str] = field(default_factory=list)
    always_summarize_newsletters: list[str] = field(
        default_factory=lambda: list(DEFAULT_ALWAYS_SUMMARIZE_NEWSLETTERS)
    )

    # [sessions]
    email_grain: str = "thread"
    dm_max_turns: int = 40
    dm_max_days: int = 7
    intake_model: str = "gemini-4-hydrogen-high"
    task_model: str = "gemini-4-neon-medium"

    # [safety]
    dry_run: bool = True
    max_retries: int = 3
    stuck_delivery_seconds: int = 300

    # [oauth]
    readonly_token_path: Path = DEFAULT_READONLY_TOKEN_PATH
    allow_shared_readonly_fallback: bool = False

    # [gate]
    gate_write_token_path: Path = DEFAULT_GATE_WRITE_TOKEN_PATH
    gate_allow_shared_oauth_fallback: bool = False
    gate_max_proposal_ttl_seconds: int = 604800
    gate_default_calendar_id: str = "primary"

    # [tasks]
    task_open_stale_days: int = 3
    task_blocked_stale_days: int = 6
    task_staleness_backoff_days: list[int] = field(default_factory=lambda: [3, 7, 14])
    skip_empty_daily_review: bool = True
    personal_tasks_path: Path | None = None

    # [dismissals]
    dismissal_mute_strikes: int = 3
    dismissal_window_days: int = 30

    # [calendar]
    calendar_ids: list[str] = field(default_factory=lambda: ["primary"])
    context_calendar_ids: list[str] = field(default_factory=list)
    prep_lead_min_minutes: int = 45
    prep_lead_max_minutes: int = 60
    enable_prep_triggers: bool = True

    # [timers]
    enable_morning_inbox_sweep: bool = True
    morning_inbox_sweep_hour_pt: int = 7
    morning_inbox_sweep_lookback_days: int = 7
    morning_inbox_sweep_max_messages: int = 30
    enable_evening_radar: bool = True
    evening_radar_hour_pt: int = 18
    evening_radar_include_inbox: bool = True
    evening_radar_unread_days: int = 7
    evening_radar_max_unread: int = 25
    enable_marketing_sweep: bool = True
    marketing_sweep_hour_pt: int = 20
    marketing_sweep_weekday: int = 6
    marketing_sweep_interval_days: int = 14
    marketing_sweep_lookback_days: int = 15
    marketing_protected_senders: list[str] = field(
        default_factory=lambda: list(DEFAULT_MARKETING_PROTECTED_SENDERS)
    )
    enable_dated_reminders: bool = True
    dated_reminders_hour_pt: int = 9
    reminders_path: Path | None = None
    enable_weekly_digest: bool = True
    weekly_digest_hour_pt: int = 20
    weekly_digest_weekday: int = 6
    weekly_digest_lookahead_days: int = 7
    weekly_digest_renewal_days: int = 30
    birthdays_csv_path: Path | None = None
    enable_birthday_reminder: bool = True
    birthday_reminder_hour_pt: int = 7
    enable_social_review: bool = True
    social_review_hour_pt: int = 20
    social_review_weekday: int = 6
    social_review_lookback_days: int = 7
    enable_core_friends_reminder: bool = True
    core_friends_hour_pt: int = 9
    core_friends_day_of_month: int = 1
    core_friends_stale_weeks: int = 8
    friends_csv_path: Path | None = None
    friends_md_path: Path | None = None

    # Runtime filesystem directories
    state_dir: Path = DEFAULT_STATE_DIR
    memory_dir: Path = DEFAULT_MEMORY_DIR
    shared_memory_dirs: list[Path] = field(default_factory=list)
    prompts_dir: Path = DEFAULT_PROMPTS_DIR
    config_path: Path | None = None

    def __post_init__(self) -> None:
        normalized_mode = str(self.runtime_mode or "").strip().lower()
        if normalized_mode not in VALID_RUNTIME_MODES:
            raise ValueError(
                f"Invalid runtime_mode {self.runtime_mode!r}; "
                f"expected one of {sorted(VALID_RUNTIME_MODES)}"
            )
        self.runtime_mode = normalized_mode
        self.use_webhook = bool(self.use_webhook)
        self.webhook_name = str(self.webhook_name or "").strip() or "BRIEF"
        self.webhook_avatar_url = str(self.webhook_avatar_url or "").strip()
        self.state_dir = Path(self.state_dir)
        self.memory_dir = Path(self.memory_dir)
        self.shared_memory_dirs = _parse_path_list(self.shared_memory_dirs)
        self.prompts_dir = Path(self.prompts_dir)
        self.readonly_token_path = Path(self.readonly_token_path)
        self.allow_shared_readonly_fallback = bool(self.allow_shared_readonly_fallback)
        self.gate_write_token_path = Path(self.gate_write_token_path)
        self.gate_allow_shared_oauth_fallback = bool(self.gate_allow_shared_oauth_fallback)
        self.gate_max_proposal_ttl_seconds = int(self.gate_max_proposal_ttl_seconds)
        self.gate_default_calendar_id = (
            str(self.gate_default_calendar_id or "primary").strip() or "primary"
        )
        if self.config_path is not None:
            self.config_path = Path(self.config_path)
        if self.personal_tasks_path is not None:
            self.personal_tasks_path = Path(self.personal_tasks_path)
        self.allowlisted_emails = _merge_unique_emails(self.allowlisted_emails)
        self.vip_senders = _merge_unique_emails(self.vip_senders)
        self.max_overnight_bypasses = max(0, int(self.max_overnight_bypasses))
        self.imminent_event_minutes = max(0, int(self.imminent_event_minutes))
        self.automated_domain_allowlist = _merge_unique_domains(self.automated_domain_allowlist)
        self.blocked_domains = _merge_unique_domains(self.blocked_domains)
        self.always_summarize_newsletters = _parse_always_summarize_newsletters(
            self.always_summarize_newsletters
        )
        self.task_open_stale_days = max(1, int(self.task_open_stale_days))
        self.task_blocked_stale_days = max(1, int(self.task_blocked_stale_days))
        self.task_staleness_backoff_days = _parse_backoff_days(self.task_staleness_backoff_days)
        self.skip_empty_daily_review = bool(self.skip_empty_daily_review)
        self.dismissal_mute_strikes = max(1, int(self.dismissal_mute_strikes))
        self.dismissal_window_days = max(1, int(self.dismissal_window_days))
        self.calendar_ids = _parse_calendar_id_list(self.calendar_ids) or ["primary"]
        self.context_calendar_ids = _parse_calendar_id_list(self.context_calendar_ids)
        self.prep_lead_min_minutes = max(0, int(self.prep_lead_min_minutes))
        self.prep_lead_max_minutes = max(
            self.prep_lead_min_minutes,
            int(self.prep_lead_max_minutes),
        )
        self.enable_prep_triggers = bool(self.enable_prep_triggers)
        self.enable_morning_inbox_sweep = bool(self.enable_morning_inbox_sweep)
        self.morning_inbox_sweep_hour_pt = max(0, min(23, int(self.morning_inbox_sweep_hour_pt)))
        self.morning_inbox_sweep_lookback_days = max(
            1, int(self.morning_inbox_sweep_lookback_days)
        )
        self.morning_inbox_sweep_max_messages = max(
            1, int(self.morning_inbox_sweep_max_messages)
        )
        self.enable_evening_radar = bool(self.enable_evening_radar)
        self.evening_radar_hour_pt = max(0, min(23, int(self.evening_radar_hour_pt)))
        self.evening_radar_include_inbox = bool(self.evening_radar_include_inbox)
        self.evening_radar_unread_days = max(1, int(self.evening_radar_unread_days))
        self.evening_radar_max_unread = max(1, int(self.evening_radar_max_unread))
        self.enable_marketing_sweep = bool(self.enable_marketing_sweep)
        self.marketing_sweep_hour_pt = max(0, min(23, int(self.marketing_sweep_hour_pt)))
        self.marketing_sweep_weekday = max(0, min(6, int(self.marketing_sweep_weekday)))
        self.marketing_sweep_interval_days = max(1, int(self.marketing_sweep_interval_days))
        self.marketing_sweep_lookback_days = max(1, int(self.marketing_sweep_lookback_days))
        self.marketing_protected_senders = _parse_protected_senders(
            self.marketing_protected_senders
        )
        self.enable_dated_reminders = bool(self.enable_dated_reminders)
        self.dated_reminders_hour_pt = max(0, min(23, int(self.dated_reminders_hour_pt)))
        if self.reminders_path is not None:
            self.reminders_path = Path(self.reminders_path)
        self.enable_weekly_digest = bool(self.enable_weekly_digest)
        self.weekly_digest_hour_pt = max(0, min(23, int(self.weekly_digest_hour_pt)))
        self.weekly_digest_weekday = max(0, min(6, int(self.weekly_digest_weekday)))
        self.weekly_digest_lookahead_days = max(1, int(self.weekly_digest_lookahead_days))
        self.weekly_digest_renewal_days = max(1, int(self.weekly_digest_renewal_days))
        if self.birthdays_csv_path is not None:
            self.birthdays_csv_path = Path(self.birthdays_csv_path)
        self.enable_birthday_reminder = bool(self.enable_birthday_reminder)
        self.birthday_reminder_hour_pt = max(0, min(23, int(self.birthday_reminder_hour_pt)))
        self.enable_social_review = bool(self.enable_social_review)
        self.social_review_hour_pt = max(0, min(23, int(self.social_review_hour_pt)))
        self.social_review_weekday = max(0, min(6, int(self.social_review_weekday)))
        self.social_review_lookback_days = max(1, int(self.social_review_lookback_days))
        self.enable_core_friends_reminder = bool(self.enable_core_friends_reminder)
        self.core_friends_hour_pt = max(0, min(23, int(self.core_friends_hour_pt)))
        self.core_friends_day_of_month = max(1, min(31, int(self.core_friends_day_of_month)))
        self.core_friends_stale_weeks = max(1, int(self.core_friends_stale_weeks))
        if self.friends_csv_path is not None:
            self.friends_csv_path = Path(self.friends_csv_path)
        if self.friends_md_path is not None:
            self.friends_md_path = Path(self.friends_md_path)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "inbox.db"

    @property
    def gate_db_path(self) -> Path:
        return self.state_dir / "gate.db"

    @property
    def cursors_path(self) -> Path:
        return self.state_dir / "cursors.json"

    @property
    def marketing_sweep_state_path(self) -> Path:
        return self.state_dir / "marketing_sweep_state.json"

    @property
    def heartbeats_dir(self) -> Path:
        return self.state_dir / "heartbeats"

    @property
    def kill_switch_path(self) -> Path:
        return self.state_dir / "kill_switch.flag"

    @property
    def proposals_pending_dir(self) -> Path:
        return self.state_dir / "proposals" / "pending"

    @property
    def proposals_archive_dir(self) -> Path:
        return self.state_dir / "proposals" / "archive"

    @property
    def outbox_pending_dir(self) -> Path:
        return self.state_dir / "outbox" / "pending"

    @property
    def outbox_archive_dir(self) -> Path:
        return self.state_dir / "outbox" / "archive"

    @property
    def receipts_pending_dir(self) -> Path:
        return self.state_dir / "receipts" / "pending"

    @property
    def receipts_archive_dir(self) -> Path:
        return self.state_dir / "receipts" / "archive"

    @property
    def preferences_path(self) -> Path:
        return self.memory_dir / "preferences.md"

    @property
    def people_path(self) -> Path:
        return self.memory_dir / "people.md"

    @property
    def intake_dir(self) -> Path:
        return self.memory_dir / "intake"

    @property
    def task_dir(self) -> Path:
        return self.memory_dir / "task"

    @classmethod
    def load(
        cls,
        config_path: Path | str | None = None,
        *,
        state_dir: Path | str | None = None,
        memory_dir: Path | str | None = None,
        prompts_dir: Path | str | None = None,
        secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    ) -> BriefConfig:
        """Load BriefConfig from explicit path, memory config, state config, or defaults.

        Owner allowlist emails are merged from TOML, BRIEF_OWNER_EMAILS env var,
        and /secrets/env.json (if present).
        """
        resolved_state = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
        resolved_memory = Path(memory_dir) if memory_dir is not None else DEFAULT_MEMORY_DIR
        resolved_prompts = Path(prompts_dir) if prompts_dir is not None else DEFAULT_PROMPTS_DIR

        chosen_path: Path | None = None
        data: dict[str, Any] = {}

        if config_path is not None:
            explicit = Path(config_path)
            if not explicit.is_file():
                raise FileNotFoundError(f"BRIEF config file not found: {explicit}")
            chosen_path = explicit
        else:
            candidates = [
                resolved_memory / "config.toml",
                resolved_state / "config.toml",
            ]
            if resolved_memory != DEFAULT_MEMORY_DIR:
                candidates.append(DEFAULT_MEMORY_DIR / "config.toml")
            if resolved_state != DEFAULT_STATE_DIR:
                candidates.append(DEFAULT_STATE_DIR / "config.toml")
            # Deduplicate while preserving lookup priority:
            # explicit -> memory_dir/config.toml -> state_dir/config.toml
            # Wait: when custom state_dir/memory_dir are passed in tests without
            # config_path, avoid leaking host /workspace/memory/private/brief/config.toml.
            if memory_dir is not None or state_dir is not None:
                candidates = [
                    resolved_memory / "config.toml",
                    resolved_state / "config.toml",
                ]
            for candidate in candidates:
                if candidate.is_file():
                    chosen_path = candidate
                    break

        if chosen_path is not None:
            with chosen_path.open("rb") as f:
                loaded = tomllib.load(f)
            if isinstance(loaded, dict):
                data = loaded

        runtime = data.get("runtime", {})
        channel = data.get("channel", {})
        owner = data.get("owner", {})
        polling = data.get("polling", {})
        limits = data.get("limits", {})
        filtering = data.get("filtering", {})
        sessions = data.get("sessions", {})
        safety = data.get("safety", {})
        oauth = data.get("oauth", {})
        gate = data.get("gate", {})
        tasks = data.get("tasks", {})
        dismissals = data.get("dismissals", {})
        calendar = data.get("calendar", {})
        timers = data.get("timers", {})
        social = data.get("social", {})
        memory = data.get("memory", {})
        if not isinstance(runtime, dict):
            runtime = {}
        if not isinstance(channel, dict):
            channel = {}
        if not isinstance(polling, dict):
            polling = {}
        if not isinstance(filtering, dict):
            filtering = {}
        if not isinstance(oauth, dict):
            oauth = {}
        if not isinstance(gate, dict):
            gate = {}
        if not isinstance(tasks, dict):
            tasks = {}
        if not isinstance(dismissals, dict):
            dismissals = {}
        if not isinstance(calendar, dict):
            calendar = {}
        if not isinstance(timers, dict):
            timers = {}
        if not isinstance(social, dict):
            social = {}
        if not isinstance(memory, dict):
            memory = {}

        toml_emails = _parse_email_list(owner.get("allowlisted_emails", []))
        vip_emails = _parse_email_list(owner.get("vip_senders", []))
        env_emails = _parse_email_list(os.environ.get("BRIEF_OWNER_EMAILS", ""))
        resolved_secrets = Path(secrets_path) if secrets_path is not None else None
        secret_emails = _load_secrets_owner_emails(resolved_secrets)

        raw_readonly_token_path = oauth.get(
            "readonly_token_path",
            polling.get("readonly_token_path", DEFAULT_READONLY_TOKEN_PATH),
        )
        if isinstance(raw_readonly_token_path, str) and not raw_readonly_token_path.strip():
            raw_readonly_token_path = DEFAULT_READONLY_TOKEN_PATH
        raw_allow_readonly_fallback = oauth.get(
            "allow_shared_readonly_fallback",
            polling.get("allow_shared_readonly_fallback", False),
        )
        env_runtime_mode = os.environ.get("BRIEF_RUNTIME_MODE", "").strip()
        raw_runtime_mode = (
            env_runtime_mode
            if env_runtime_mode
            else runtime.get("mode", "all")
        )

        raw_write_token_path = gate.get(
            "write_token_path",
            gate.get("gate_write_token_path", DEFAULT_GATE_WRITE_TOKEN_PATH),
        )
        raw_allow_fallback = gate.get(
            "allow_shared_oauth_fallback",
            gate.get("gate_allow_shared_oauth_fallback", False),
        )
        raw_max_ttl = gate.get(
            "max_proposal_ttl_seconds",
            gate.get("gate_max_proposal_ttl_seconds", 604800),
        )
        raw_default_cal_id = gate.get(
            "default_calendar_id",
            gate.get("gate_default_calendar_id", "primary"),
        )
        is_isolated = state_dir is not None or memory_dir is not None or config_path is not None
        personal_tasks_path = _resolve_optional_path(
            tasks,
            timers,
            "personal_tasks_path",
            DEFAULT_PERSONAL_TASKS_PATH,
            is_isolated=is_isolated,
        )
        reminders_path = _resolve_optional_path(
            timers,
            tasks,
            "reminders_path",
            DEFAULT_REMINDERS_PATH,
            is_isolated=is_isolated,
        )
        birthdays_csv_path = _resolve_optional_path(
            timers,
            social,
            "birthdays_csv_path",
            DEFAULT_BIRTHDAYS_CSV_PATH,
            is_isolated=is_isolated,
        )
        friends_csv_path = _resolve_optional_path(
            timers,
            social,
            "friends_csv_path",
            DEFAULT_FRIENDS_CSV_PATH,
            is_isolated=is_isolated,
        )
        friends_md_path = _resolve_optional_path(
            timers,
            social,
            "friends_md_path",
            DEFAULT_FRIENDS_MD_PATH,
            is_isolated=is_isolated,
        )
        if "shared_read_dirs" in memory:
            shared_memory_dirs = _parse_path_list(memory.get("shared_read_dirs"))
        elif resolved_memory.resolve() == DEFAULT_MEMORY_DIR.resolve():
            shared_memory_dirs = list(DEFAULT_SHARED_MEMORY_DIRS)
        else:
            shared_memory_dirs = []

        return cls(
            runtime_mode=str(raw_runtime_mode),
            channel_id=int(channel.get("channel_id", DEFAULT_CHANNEL_ID)),
            use_webhook=bool(channel.get("use_webhook", True)),
            webhook_name=str(channel.get("webhook_name", "BRIEF") or "BRIEF"),
            webhook_avatar_url=str(channel.get("webhook_avatar_url") or ""),
            allowlisted_emails=_merge_unique_emails(toml_emails, env_emails, secret_emails),
            vip_senders=vip_emails,
            gmail_interval_seconds=int(polling.get("gmail_interval_seconds", 120)),
            calendar_interval_seconds=int(polling.get("calendar_interval_seconds", 300)),
            router_interval_seconds=int(polling.get("router_interval_seconds", 15)),
            max_events_per_hour=int(limits.get("max_events_per_hour", 30)),
            max_proactive_messages_per_day=int(limits.get("max_proactive_messages_per_day", 0)),
            max_overnight_bypasses=int(limits.get("max_overnight_bypasses", 3)),
            imminent_event_minutes=int(limits.get("imminent_event_minutes", 60)),
            quiet_hours_start=str(limits.get("quiet_hours_start", "22:00")),
            quiet_hours_end=str(limits.get("quiet_hours_end", "07:00")),
            timezone=str(limits.get("timezone", "America/Los_Angeles")),
            automated_domain_allowlist=_parse_domain_list(
                filtering.get("automated_domain_allowlist", [])
            ),
            blocked_domains=_parse_domain_list(filtering.get("blocked_domains", [])),
            always_summarize_newsletters=_parse_always_summarize_newsletters(
                filtering.get("always_summarize_newsletters")
            ),
            email_grain=str(sessions.get("email_grain", "thread")),
            dm_max_turns=int(sessions.get("dm_max_turns", 40)),
            dm_max_days=int(sessions.get("dm_max_days", 7)),
            intake_model=str(sessions.get("intake_model", "gemini-4-hydrogen-high")),
            task_model=str(sessions.get("task_model", "gemini-4-neon-medium")),
            dry_run=bool(safety.get("dry_run", True)),
            max_retries=int(safety.get("max_retries", 3)),
            stuck_delivery_seconds=int(safety.get("stuck_delivery_seconds", 300)),
            readonly_token_path=Path(raw_readonly_token_path),
            allow_shared_readonly_fallback=bool(raw_allow_readonly_fallback),
            gate_write_token_path=Path(raw_write_token_path),
            gate_allow_shared_oauth_fallback=bool(raw_allow_fallback),
            gate_max_proposal_ttl_seconds=int(raw_max_ttl),
            gate_default_calendar_id=str(raw_default_cal_id),
            task_open_stale_days=int(tasks.get("open_stale_days", 3)),
            task_blocked_stale_days=int(tasks.get("blocked_stale_days", 6)),
            task_staleness_backoff_days=_parse_backoff_days(
                tasks.get("staleness_backoff_days", [3, 7, 14])
            ),
            skip_empty_daily_review=bool(tasks.get("skip_empty_daily_review", True)),
            personal_tasks_path=personal_tasks_path,
            dismissal_mute_strikes=int(dismissals.get("mute_strikes", 3)),
            dismissal_window_days=int(dismissals.get("window_days", 30)),
            calendar_ids=_parse_calendar_id_list(
                calendar.get("calendar_ids", ["primary"])
            )
            or ["primary"],
            context_calendar_ids=_parse_calendar_id_list(
                calendar.get("context_calendar_ids", [])
            ),
            prep_lead_min_minutes=int(calendar.get("prep_lead_min_minutes", 45)),
            prep_lead_max_minutes=int(calendar.get("prep_lead_max_minutes", 60)),
            enable_prep_triggers=bool(calendar.get("enable_prep_triggers", True)),
            enable_morning_inbox_sweep=bool(timers.get("enable_morning_inbox_sweep", True)),
            morning_inbox_sweep_hour_pt=int(timers.get("morning_inbox_sweep_hour_pt", 7)),
            morning_inbox_sweep_lookback_days=int(
                timers.get("morning_inbox_sweep_lookback_days", 7)
            ),
            morning_inbox_sweep_max_messages=int(
                timers.get("morning_inbox_sweep_max_messages", 30)
            ),
            enable_evening_radar=bool(timers.get("enable_evening_radar", True)),
            evening_radar_hour_pt=int(timers.get("evening_radar_hour_pt", 18)),
            evening_radar_include_inbox=bool(timers.get("evening_radar_include_inbox", True)),
            evening_radar_unread_days=int(timers.get("evening_radar_unread_days", 7)),
            evening_radar_max_unread=int(timers.get("evening_radar_max_unread", 25)),
            enable_marketing_sweep=bool(timers.get("enable_marketing_sweep", True)),
            marketing_sweep_hour_pt=int(timers.get("marketing_sweep_hour_pt", 20)),
            marketing_sweep_weekday=int(timers.get("marketing_sweep_weekday", 6)),
            marketing_sweep_interval_days=int(timers.get("marketing_sweep_interval_days", 14)),
            marketing_sweep_lookback_days=int(timers.get("marketing_sweep_lookback_days", 15)),
            marketing_protected_senders=_parse_protected_senders(
                timers.get("marketing_protected_senders")
            ),
            enable_dated_reminders=bool(timers.get("enable_dated_reminders", True)),
            dated_reminders_hour_pt=int(timers.get("dated_reminders_hour_pt", 9)),
            reminders_path=reminders_path,
            enable_weekly_digest=bool(timers.get("enable_weekly_digest", True)),
            weekly_digest_hour_pt=int(timers.get("weekly_digest_hour_pt", 20)),
            weekly_digest_weekday=int(timers.get("weekly_digest_weekday", 6)),
            weekly_digest_lookahead_days=int(timers.get("weekly_digest_lookahead_days", 7)),
            weekly_digest_renewal_days=int(timers.get("weekly_digest_renewal_days", 30)),
            birthdays_csv_path=birthdays_csv_path,
            enable_birthday_reminder=bool(timers.get("enable_birthday_reminder", True)),
            birthday_reminder_hour_pt=int(timers.get("birthday_reminder_hour_pt", 7)),
            enable_social_review=bool(timers.get("enable_social_review", True)),
            social_review_hour_pt=int(timers.get("social_review_hour_pt", 20)),
            social_review_weekday=int(timers.get("social_review_weekday", 6)),
            social_review_lookback_days=int(timers.get("social_review_lookback_days", 7)),
            enable_core_friends_reminder=bool(
                timers.get("enable_core_friends_reminder", True)
            ),
            core_friends_hour_pt=int(timers.get("core_friends_hour_pt", 9)),
            core_friends_day_of_month=int(timers.get("core_friends_day_of_month", 1)),
            core_friends_stale_weeks=int(timers.get("core_friends_stale_weeks", 8)),
            friends_csv_path=friends_csv_path,
            friends_md_path=friends_md_path,
            state_dir=resolved_state,
            memory_dir=resolved_memory,
            shared_memory_dirs=shared_memory_dirs,
            prompts_dir=resolved_prompts,
            config_path=chosen_path,
        )


def _resolve_kill_switch_path(target: BriefConfig | Path | str) -> Path:
    if isinstance(target, BriefConfig):
        return target.kill_switch_path
    path = Path(target)
    if path.name == "kill_switch.flag" or path.suffix == ".flag":
        return path
    return path / "kill_switch.flag"


def is_kill_switch_active(state_dir_or_config: BriefConfig | Path | str) -> bool:
    """Return True if the BRIEF kill_switch.flag file exists."""
    return _resolve_kill_switch_path(state_dir_or_config).exists()


def set_kill_switch(
    state_dir_or_config: BriefConfig | Path | str,
    active: bool,
    reason: str = "",
) -> Path:
    """Enable or disable the BRIEF kill_switch.flag atomically."""
    flag_path = _resolve_kill_switch_path(state_dir_or_config)
    if active:
        flag_path.parent.mkdir(parents=True, exist_ok=True)
        payload = reason.strip() or f"activated_at={int(time.time())}"
        tmp_path = flag_path.with_name(f".{flag_path.name}.tmp.{os.getpid()}")
        with tmp_path.open("w", encoding="utf-8") as f:
            f.write(payload + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, flag_path)
    else:
        flag_path.unlink(missing_ok=True)
    return flag_path


def _sanitize_spool_token(value: str, fallback: str) -> str:
    cleaned = _SAFE_SPOOL_TOKEN_RE.sub("_", str(value or "").strip()).strip("._-")
    return cleaned or fallback


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write a JSON payload via `.tmp` -> fsync -> os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def write_outbox_spool_atomic(
    outbox_pending_dir: Path | str,
    *,
    text: str,
    kind: str = "delivery",
    tag: str = "",
    event: Mapping[str, Any] | None = None,
    urgent: bool = False,
    now: float | None = None,
) -> Path:
    """Atomically spool a Discord outbox payload into `outbox/pending/*.json`."""
    if event is not None and not isinstance(event, Mapping):
        raise TypeError("event must be a mapping or None")
    ts = time.time() if now is None else float(now)
    ts_ms = max(0, int(ts * 1000))
    spool_id = f"{ts_ms:013d}-{uuid.uuid4().hex[:12]}"
    payload: dict[str, Any] = {
        "id": spool_id,
        "kind": str(kind or "delivery").strip() or "delivery",
        "text": str(text),
        "tag": str(tag or "").strip(),
        "urgent": bool(urgent),
        "created_at": ts,
        "event": dict(event) if event is not None else None,
    }
    target_path = Path(outbox_pending_dir) / f"{spool_id}.json"
    return _atomic_write_json(target_path, payload)


def write_receipt_spool_atomic(
    receipts_pending_dir: Path | str,
    *,
    proposal_id: str,
    status: str,
    action: str,
    target_tag: str,
    external_id: str,
    sender: str,
    body: str,
    received_at: float,
    payload: Mapping[str, Any] | None = None,
) -> Path:
    """Atomically spool a gate execution receipt into `receipts/pending/*.json`."""
    if payload is not None and not isinstance(payload, Mapping):
        raise TypeError("payload must be a mapping or None")
    received_ts = float(received_at)
    ts_ms = max(0, int(received_ts * 1000))
    safe_pid = _sanitize_spool_token(proposal_id, "proposal")
    safe_status = _sanitize_spool_token(status, "status")
    filename = f"{ts_ms:013d}-{safe_pid}-{safe_status}-{uuid.uuid4().hex[:8]}.json"
    record: dict[str, Any] = {
        "type": "gate_receipt",
        "proposal_id": str(proposal_id),
        "status": str(status),
        "action": str(action),
        "source": "internal",
        "key": f"gate-receipt:{proposal_id}",
        "target_tag": str(target_tag),
        "external_id": str(external_id),
        "sender": str(sender),
        "body": str(body),
        "received_at": received_ts,
        "payload": dict(payload) if payload is not None else None,
    }
    target_path = Path(receipts_pending_dir) / filename
    return _atomic_write_json(target_path, record)


def touch_heartbeat(
    heartbeats_dir: Path | str,
    name: str,
    now: float | None = None,
) -> Path:
    """Atomically write a component heartbeat timestamp (Unix epoch seconds)."""
    hb_dir = Path(heartbeats_dir)
    hb_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(name).name
    if not safe_name or safe_name in {".", ".."}:
        raise ValueError(f"Invalid heartbeat name: {name!r}")
    target = hb_dir / f"{safe_name}.hb"
    tmp_path = hb_dir / f".{safe_name}.hb.tmp.{os.getpid()}"
    ts = time.time() if now is None else float(now)
    with tmp_path.open("w", encoding="utf-8") as f:
        f.write(f"{ts:.6f}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target)
    return target


_DEFAULT_PREFERENCES_MD = """# BRIEF Preferences

- Timezone: America/Los_Angeles (PT)
- Quiet hours: 22:00-07:00 PT (urgent owner messages bypass; routine digests wait until morning)
- Default style: concise bullet points with explicit PT timestamps
"""

_DEFAULT_PEOPLE_MD = """# BRIEF People & Contacts

Record trusted senders, roles, and communication context here.
"""


def ensure_memory_scaffold(memory_dir: Path | str) -> Path:
    """Idempotently initialize BRIEF private memory directories and starter files."""
    root = Path(memory_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / "intake").mkdir(parents=True, exist_ok=True)
    (root / "task").mkdir(parents=True, exist_ok=True)

    prefs = root / "preferences.md"
    if not prefs.exists():
        prefs.write_text(_DEFAULT_PREFERENCES_MD, encoding="utf-8")

    people = root / "people.md"
    if not people.exists():
        people.write_text(_DEFAULT_PEOPLE_MD, encoding="utf-8")

    return root
