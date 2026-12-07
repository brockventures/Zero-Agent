"""
bridge_checklist.py — Discord Components V2 Live Subtask Checklist Tracker & Card Renderer.

Decoupled from Discord bridge globals for clean unit testability. Intercepts AGY's
`update_steps` tool payloads from `agy --output-format=stream-json`, tracks per-step
timing and completion state, and renders a live-updating Components V2 `LayoutView` card.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import discord

from tools.bridge_formatting import (
    generate_concise_thread_title,
    resolve_snowflakes_for_push_preview,
)

logger = logging.getLogger(__name__)

VALID_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "done", "skipped", "failed"}
)
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "skipped", "failed"})

ACCENT_COLOR_ACTIVE: int = 0x7AA2F7
ACCENT_COLOR_DONE: int = 0x73DACA
ACCENT_COLOR_PARTIAL: int = 0xE0AF68
ACCENT_COLOR_FAILED: int = 0xF7768E
ACCENT_COLOR_MIGRATED: int = 0x9AA5CE
ACCENT_COLOR_RETRY: int = 0xE0AF68
ACCENT_COLOR_INTERRUPTED: int = 0xF7768E

MAX_RENDERED_STEPS: int = 12
MAX_V2_COMPONENTS: int = 40
MAX_V2_CONTENT_CHARS: int = 3800
MAX_STEP_DIVIDERS_THRESHOLD: int = 8

_INTERNAL_ENVELOPE_PREFIXES: tuple[str, ...] = (
    "[FORGE",
    "[System Time",
    "[GIF Cadence",
    "[Bridge Execution",
    "[ACTIVE MEMORY",
    "[DISCORD MESSAGE",
    "[RECENT DISCORD",
    "[ZERO VAULT",
    "[SYSTEM REBOOT",
    "[PREVIOUS SESSION CARRY-FORWARD",
    "[CURRENT USER PROMPT]",
    "[USER MID-TURN STEERING UPDATE]",
    "[MID-TURN GROUP CONVERSATION UPDATE]",
    "[ORIGINAL IN-FLIGHT TASK",
    "[NEW DIRECTIVE RECEIVED MID-TURN]",
    "[UPSTREAM INFRASTRUCTURE ESCALATION",
    "[CRAB CAVERN MULTI-AGENT",
    "[INBOUND MESSAGE",
    "--- UNSEEN CHANNEL MESSAGES",
    "--- END UNSEEN CHANNEL MESSAGES",
    "📡 **[Ivy Escalation",
    "**[Ivy Escalation",
)

_SILENT_ENVELOPE_MARKERS: tuple[str, ...] = (
    "[FORGE BUILD FAILURE ENVELOPE",
    "[SYSTEM REBOOT & STARTUP EVENT]",
)


def is_internal_silent_envelope(prompt: str | None) -> bool:
    """Return True when prompt is an internal silent envelope that suppresses checklist cards."""
    if not isinstance(prompt, str) or not prompt:
        return False
    return any(marker in prompt for marker in _SILENT_ENVELOPE_MARKERS)


def _has_internal_envelope_marker(text: str) -> bool:
    folded = text.casefold()
    return any(prefix.casefold() in folded for prefix in _INTERNAL_ENVELOPE_PREFIXES)


_UNSEEN_MESSAGES_BLOCK_RE = re.compile(
    r"---\s*UNSEEN CHANNEL MESSAGES\b.*?---\s*END UNSEEN CHANNEL MESSAGES\s*---",
    re.DOTALL | re.IGNORECASE,
)
_IVY_UPSTREAM_ESCALATION_RE = re.compile(
    r"\[UPSTREAM INFRASTRUCTURE ESCALATION[^\]]*\]:?(?:[ \t]*\n+[ \t]*Ivy has escalated[^\n]*)?",
    re.IGNORECASE,
)
_IVY_PROXY_ESCALATION_RE = re.compile(
    r"(?:📡[ \t]*)?\*\*\[Ivy Escalation[^\]]*\]:?\*\*",
    re.IGNORECASE,
)
_WRAPPER_SECTION_BLOCK_RE = re.compile(
    r"(?m)^\[(?:System Time|GIF Cadence|Bridge Execution|ACTIVE MEMORY|PREVIOUS SESSION CARRY-FORWARD|ZERO VAULT|DISCORD MESSAGE|RECENT DISCORD|SYSTEM REBOOT)[^\]]*\]:?[^\n]*(?:\n[ \t]*(?:[•\-\*]|[ \t]{2,})[^\n]*)*",
    re.IGNORECASE,
)
_DISCORD_MENTION_RE = re.compile(r"<(?:@!?|#|@&)\d+>")


def _strip_internal_wrapper_blocks(text: str) -> str:
    """Remove known bridge metadata wrappers from a prompt slice."""
    cleaned = _IVY_UPSTREAM_ESCALATION_RE.sub("", text)
    cleaned = _IVY_PROXY_ESCALATION_RE.sub("", cleaned)
    cleaned = _WRAPPER_SECTION_BLOCK_RE.sub("", cleaned)
    crit_idx = cleaned.find("CRITICAL INSTRUCTIONS FOR REVISED TURN:")
    if crit_idx != -1:
        cleaned = cleaned[:crit_idx]
    return cleaned.strip()


def sanitize_checklist_title(title: str | None = None, *, prompt: str | None = None) -> str:
    """Resolve a clean human-readable card title, stripping internal system/FORGE headers."""
    if isinstance(title, str):
        clean_title = title.strip()
        if clean_title and not _has_internal_envelope_marker(clean_title):
            return clean_title

    source = (
        prompt.strip()
        if isinstance(prompt, str) and prompt.strip()
        else (title.strip() if isinstance(title, str) else "")
    )
    if not source:
        return "Active Task"

    # Remove unseen-message blocks before slicing steering/prompt markers so nested
    # unseen blocks inside a steered directive cannot shadow the latest directive.
    source = _UNSEEN_MESSAGES_BLOCK_RE.sub("", source).strip()
    if not source:
        return "Active Task"

    steering_matches = list(
        re.finditer(r"\[NEW DIRECTIVE RECEIVED MID-TURN\]:", source)
    )
    marker_matches = list(
        re.finditer(
            r"(?:\[CURRENT USER PROMPT\]:|--- END [^\r\n]*?---|\[INBOUND MESSAGE[^\]]*\]:)",
            source,
        )
    )
    if steering_matches and (
        not marker_matches or steering_matches[-1].start() > marker_matches[-1].start()
    ):
        directive = source[steering_matches[-1].end() :]
        crit_idx = directive.find("CRITICAL INSTRUCTIONS FOR REVISED TURN:")
        if crit_idx != -1:
            directive = directive[:crit_idx]
        directive = directive.strip()
        if len(directive) >= 2 and directive[0] == directive[-1] and directive[0] in ('"', "'"):
            directive = directive[1:-1].strip()
        source = directive
    elif marker_matches:
        source = source[marker_matches[-1].end() :].strip()

    # Extract explicit FORGE build titles only after slicing to the active prompt segment.
    build_match = re.search(r"\*\*Build Title:\*\*\s*([^\r\n]+)", source)
    if build_match:
        build_title = build_match.group(1).strip()
        if build_title:
            return build_title

    source = _strip_internal_wrapper_blocks(source)
    if not source:
        return "Active Task"

    lines = source.splitlines()
    idx = 0
    in_header_block = False
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            idx += 1
            continue
        if re.match(r"^\[[^\]]+\]", stripped):
            in_header_block = True
            idx += 1
            continue
        if in_header_block and stripped.startswith(("•", "- ", "* ")):
            idx += 1
            continue
        break

    cleaned = "\n".join(lines[idx:]).strip()
    cleaned = _DISCORD_MENTION_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return "Active Task"
    return generate_concise_thread_title(cleaned) or "Active Task"

_DISCORD_OP_ERRORS = (
    discord.DiscordException,
    aiohttp.ClientError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    RuntimeError,
)


_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_STEP_CALL_SYNTAX_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_.]*\([^()]*\)")
_STEP_EMPTY_PARENS_RE = re.compile(r"\([^A-Za-z0-9]*\)")
_STEP_EMPTY_BRACKETS_RE = re.compile(r"\[[^A-Za-z0-9]*\]")
_STEP_WINDOWS_PATH_RE = re.compile(r"\b[A-Za-z]:\\(?:[A-Za-z0-9_.-]+\\)*[A-Za-z0-9_.-]+")
_STEP_ABS_OR_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/])(?:~|\.{1,2})?(?:/[A-Za-z0-9_.@-]+)+/?"
)
_STEP_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])(?:"
    r"\.[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.@-]+)+"
    r"|[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.@-]+){2,}"
    r"|[A-Za-z0-9_.-]*[_.][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.@-]+)+"
    r"|[A-Za-z0-9_.-]+/(?:[A-Za-z0-9_.@-]*[_.][A-Za-z0-9_.@-]*)"
    r")/?(?![A-Za-z0-9_.-])"
)
_STEP_FILE_EXT_RE = re.compile(
    r"(?:(?<=[A-Za-z0-9_*-])|(?<=^)|(?<=[\s(\"'`]))"
    r"\.(?:py|pyi|pyc|js|jsx|ts|tsx|mjs|cjs|json|jsonl|yaml|yml|toml|ini|cfg|conf|md|mdx|txt|log|csv|tsv|sql|db|sqlite|sqlite3|sh|bash|zsh|ps1|bat|cmd|css|scss|less|html|htm|xml|svg|png|jpg|jpeg|gif|webp|pdf|lock|env|go|rs|java|kt|c|cpp|h|hpp|rb|php)"
    r"\b",
    re.IGNORECASE,
)
_STEP_TRAILING_PREPOSITION_RE = re.compile(
    r"\s+\b(?:in|on|at|to|from|for|of|with|via|and|or)\b$",
    re.IGNORECASE,
)


def sanitize_step_title(title: str | None) -> str:
    """Strip file paths, file extensions, and parenthesized call syntax from a checklist step title."""
    if not isinstance(title, str):
        return "Active step"
    raw = " ".join(title.split())
    if not raw:
        return "Active step"

    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", raw).replace("`", "")
    for _ in range(4):
        updated = _STEP_CALL_SYNTAX_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = _STEP_WINDOWS_PATH_RE.sub("", cleaned)
    cleaned = _STEP_ABS_OR_HOME_PATH_RE.sub("", cleaned)
    cleaned = _STEP_REL_PATH_RE.sub("", cleaned)
    cleaned = _STEP_FILE_EXT_RE.sub("", cleaned)
    cleaned = re.sub(r"(?<![A-Za-z0-9])\*+(?=\s|$)", "", cleaned)

    for _ in range(3):
        updated = _STEP_EMPTY_PARENS_RE.sub("", _STEP_EMPTY_BRACKETS_RE.sub("", cleaned))
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = " ".join(cleaned.split())
    cleaned = re.sub(r"\s+([,;:])", r"\1", cleaned)
    cleaned = re.sub(r"[,;:]\s*([,;:])", r"\1", cleaned)
    cleaned = re.sub(r"^[\s,:;\-–—/|\\()\[\]*]+|[\s,:;\-–—/|\\(\[*]+$", "", cleaned).strip()
    while cleaned.endswith(")") and cleaned.count(")") > cleaned.count("("):
        cleaned = cleaned[:-1].rstrip()
    while cleaned.startswith("(") and cleaned.count("(") > cleaned.count(")"):
        cleaned = cleaned[1:].lstrip()

    if cleaned != raw:
        for _ in range(2):
            trimmed = _STEP_TRAILING_PREPOSITION_RE.sub("", cleaned).strip()
            trimmed = re.sub(r"[\s,:;\-–—/|\\(\[*]+$", "", trimmed).strip()
            if trimmed == cleaned:
                break
            cleaned = trimmed

    if not re.search(r"[A-Za-z0-9]", cleaned):
        return "Active step"
    return cleaned


def _truncate_text(text: str, max_len: int) -> str:
    """Collapse internal newlines and truncate cleanly with an ellipsis."""
    cleaned = " ".join(str(text or "").split())
    if max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return "…"
    return cleaned[: max_len - 1].rstrip() + "…"


def _normalize_http_url(url: Any) -> str | None:
    """Return a stripped http(s) URL string if valid, otherwise None."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned
    return None


def _normalize_status(raw_status: Any) -> str:
    """Normalize raw step status strings to canonical checklist statuses."""
    if not isinstance(raw_status, str):
        return "pending"
    norm = raw_status.strip().lower().replace("-", "_").replace(" ", "_")
    if norm in VALID_STATUSES:
        return norm
    return "pending"


def format_step_duration(seconds: float) -> str:
    """Format elapsed seconds into compact human-readable durations (e.g. '0s', '42s', '1m 20s', '1h 2m')."""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return "0s"
    if not math.isfinite(val) or val <= 0:
        return "0s"

    total = round(val)
    if total < 60:
        return f"{total}s"
    if total < 3600:
        mins, secs = divmod(total, 60)
        return f"{mins}m {secs}s" if secs else f"{mins}m"
    hours, rem = divmod(total, 3600)
    mins = rem // 60
    return f"{hours}h {mins}m" if mins else f"{hours}h"


@dataclass
class ChecklistStep:
    """Represents a single subtask item in a live checklist card."""

    title: str
    status: str = "pending"
    started_at: float | None = None
    completed_at: float | None = None


@dataclass
class ChecklistTracker:
    """Maintains ordered checklist state, per-step timing, and turn finalization semantics."""

    turn_start_time: float = field(default_factory=time.time)
    steps: list[ChecklistStep] = field(default_factory=list)
    finalized: bool = False
    final_state: str | None = None
    finalized_at: float | None = None
    explicit_mode: bool = False

    def __post_init__(self) -> None:
        if self.turn_start_time is None:
            self.turn_start_time = time.time()
        else:
            self.turn_start_time = float(self.turn_start_time)

    @property
    def total_count(self) -> int:
        return len(self.steps)

    @property
    def done_count(self) -> int:
        return sum(1 for step in self.steps if step.status == "done")

    def elapsed_seconds(self, now: float | None = None) -> float:
        end_ts = (
            self.finalized_at
            if self.finalized and self.finalized_at is not None
            else (float(now) if now is not None else time.time())
        )
        return max(0.0, end_ts - self.turn_start_time)

    def apply_steps(self, raw_steps: list[dict[str, Any]], now: float | None = None) -> bool:
        """Replace checklist snapshot while preserving timing for matching titles.

        Returns True only when the normalized `(title, status)` snapshot changed.
        """
        if self.finalized or not isinstance(raw_steps, list):
            return False

        ts = float(now) if now is not None else time.time()
        prior_by_key: dict[str, deque[ChecklistStep]] = defaultdict(deque)
        for existing in self.steps:
            prior_by_key[existing.title.strip().casefold()].append(existing)

        parsed: list[ChecklistStep] = []
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            raw_title = item.get("title")
            if not isinstance(raw_title, str):
                continue
            title = raw_title.strip()
            if not title:
                continue

            new_status = _normalize_status(item.get("status"))
            key = title.casefold()
            prev = prior_by_key[key].popleft() if prior_by_key[key] else None

            started_at = prev.started_at if prev else None
            completed_at = prev.completed_at if prev else None

            if new_status == "pending":
                started_at = None
                completed_at = None
            elif new_status == "in_progress":
                if started_at is None:
                    started_at = ts
                completed_at = None
            elif new_status in ("done", "failed"):
                if started_at is None:
                    started_at = ts
                if completed_at is None or (prev is not None and prev.status != new_status):
                    completed_at = ts
            elif new_status == "skipped" and (
                completed_at is None or (prev is not None and prev.status != new_status)
            ):
                completed_at = ts

            parsed.append(
                ChecklistStep(
                    title=title,
                    status=new_status,
                    started_at=started_at,
                    completed_at=completed_at,
                )
            )

        if not parsed:
            return False

        self.explicit_mode = True
        old_sig = [(s.title, s.status) for s in self.steps]
        new_sig = [(s.title, s.status) for s in parsed]
        if old_sig == new_sig:
            return False

        self.steps = parsed
        return True

    def finalize(
        self,
        now: float | None = None,
        failed: bool = False,
        timed_out: bool = False,
    ) -> bool:
        """Finalize checklist state, converting any remaining in-progress steps so spinners never stall."""
        if self.finalized:
            return False

        ts = float(now) if now is not None else time.time()
        in_progress_target = "failed" if (failed or timed_out) else "done"

        for step in self.steps:
            if step.status == "in_progress":
                step.status = in_progress_target
                if step.started_at is None:
                    step.started_at = ts
                step.completed_at = ts

        if timed_out:
            self.final_state = "timed_out"
        elif failed or any(s.status == "failed" for s in self.steps):
            self.final_state = "failed"
        elif any(s.status == "pending" for s in self.steps):
            self.final_state = "partial"
        else:
            self.final_state = "done"

        self.finalized = True
        self.finalized_at = ts
        return True


def _is_update_steps_tool_name(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    norm = name.strip().lower()
    return norm == "update_steps" or norm.endswith(":update_steps")


def _coerce_params_dict(raw_params: Any) -> dict[str, Any] | None:
    if raw_params is None:
        return None
    if isinstance(raw_params, dict):
        return raw_params
    if isinstance(raw_params, str):
        stripped = raw_params.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_steps_from_container(container: dict[str, Any]) -> list[dict[str, Any]] | None:
    tool_info = container.get("tool_info")
    if not isinstance(tool_info, dict):
        tool_info = {}

    tname = (
        container.get("tool_name")
        or container.get("name")
        or tool_info.get("name")
        or tool_info.get("tool_name")
    )
    if not _is_update_steps_tool_name(tname):
        return None

    param_candidates = (
        tool_info.get("parameters"),
        tool_info.get("arguments"),
        tool_info.get("args"),
        tool_info.get("input"),
        container.get("parameters"),
        container.get("arguments"),
        container.get("args"),
        container.get("input"),
    )

    for candidate in param_candidates:
        params = _coerce_params_dict(candidate)
        if not params or "steps" not in params:
            continue
        raw_steps = params.get("steps")
        if isinstance(raw_steps, str):
            try:
                raw_steps = json.loads(raw_steps)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        if not isinstance(raw_steps, list) or not raw_steps:
            continue

        validated: list[dict[str, str]] = []
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            raw_title = item.get("title")
            if not isinstance(raw_title, str) or not raw_title.strip():
                continue
            validated.append(
                {
                    "title": sanitize_step_title(raw_title),
                    "status": _normalize_status(item.get("status")),
                }
            )
        if validated:
            return validated

    return None


def extract_update_steps_payload(event: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Extract a validated non-empty `steps` list from an AGY stream-json event."""
    if not isinstance(event, dict):
        return None

    ev_type = event.get("event") or event.get("type")

    if ev_type == "step_update" or "step_update" in event:
        step = event.get("step_update")
        if isinstance(step, dict):
            extracted = _extract_steps_from_container(step)
            if extracted is not None:
                return extracted

    if ev_type in ("tool", "tool_call", "tool_use") or any(
        k in event for k in ("tool_name", "tool_info", "parameters", "arguments", "args", "input")
    ):
        extracted = _extract_steps_from_container(event)
        if extracted is not None:
            return extracted

    for nested_key in ("tool", "tool_call", "tool_use"):
        nested = event.get(nested_key)
        if isinstance(nested, dict):
            extracted = _extract_steps_from_container(nested)
            if extracted is not None:
                return extracted

    return None


def _resolve_state_presentation(
    tracker: ChecklistTracker,
    state_override: str | None = None,
    accent_color_override: int | None = None,
) -> tuple[str, int]:
    if state_override is not None:
        return state_override, (
            accent_color_override if accent_color_override is not None else ACCENT_COLOR_MIGRATED
        )

    if not tracker.finalized:
        color = accent_color_override if accent_color_override is not None else ACCENT_COLOR_ACTIVE
        return "In Progress", color

    state_map = {
        "done": ("Completed", ACCENT_COLOR_DONE),
        "partial": ("Partially Completed", ACCENT_COLOR_PARTIAL),
        "failed": ("Failed", ACCENT_COLOR_FAILED),
        "timed_out": ("Timed Out", ACCENT_COLOR_FAILED),
    }
    resolved_final_state = tracker.final_state or "done"
    if resolved_final_state == "done" and any(
        s.status in ("pending", "in_progress") for s in tracker.steps
    ):
        resolved_final_state = "partial"

    label, default_color = state_map.get(
        resolved_final_state, ("Completed", ACCENT_COLOR_DONE)
    )
    color = accent_color_override if accent_color_override is not None else default_color
    return label, color


def _format_step_line(
    step: ChecklistStep,
    *,
    step_title_max: int,
    fallback_now: float,
    pause_spinners: bool = False,
) -> str:
    title = _truncate_text(sanitize_step_title(step.title), step_title_max)
    status = step.status

    if status == "done":
        if step.started_at is not None and step.completed_at is not None:
            dur = format_step_duration(max(0.0, step.completed_at - step.started_at))
        else:
            dur = "0s"
        return f"✅ {title} · *{dur}*"

    if status == "in_progress":
        if pause_spinners:
            return f"⏸️ **{title}**"
        started_at = step.started_at if step.started_at is not None else fallback_now
        dur = format_step_duration(max(0.0, fallback_now - started_at))
        return f"🔄 **{title}** · *{dur}*"

    if status == "failed":
        if step.started_at is not None and step.completed_at is not None:
            dur = format_step_duration(max(0.0, step.completed_at - step.started_at))
        else:
            dur = "0s"
        return f"❌ **{title}** · *{dur}*"

    if status == "skipped":
        return f"⏭️ ~~{title}~~"

    return f"○ {title}"


def _count_v2_components(view: discord.ui.LayoutView) -> int:
    """Count total Components V2 items recursively inside a LayoutView."""
    total = getattr(view, "total_children_count", None)
    if isinstance(total, int):
        return total
    return sum(1 for _ in view.walk_children())


def _clone_steps(steps: list[ChecklistStep] | None) -> list[ChecklistStep]:
    """Return shallow copies of ChecklistStep entries so trackers do not alias."""
    if not steps:
        return []
    return [
        ChecklistStep(
            title=s.title,
            status=s.status,
            started_at=s.started_at,
            completed_at=s.completed_at,
        )
        for s in steps
    ]


_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_PUSH_PREVIEW_MD_TOKENS_RE = re.compile(r"\*\*|\*|~~|`|#")
_PUSH_PREVIEW_MD_TOKENS_KEEP_CHANNEL_RE = re.compile(r"\*\*|\*|~~|`|(?<!<)#")


def _extract_target_guild_and_client(target: Any) -> tuple[Any, Any]:
    """Safely extract Discord `(guild, client)` from a message, channel, or thread target."""
    if target is None:
        return None, None
    target_ch = getattr(target, "channel", target)
    guild = getattr(target_ch, "guild", None) or getattr(target, "guild", None)
    client_obj = None
    try:
        state = getattr(target_ch, "_state", None)
        get_client = getattr(state, "_get_client", None)
        if callable(get_client) and not inspect.iscoroutinefunction(get_client):
            maybe_client = get_client()
            if inspect.iscoroutine(maybe_client):
                maybe_client.close()
            else:
                client_obj = maybe_client
    except Exception:  # noqa: BLE001
        client_obj = None
    return guild, client_obj


def _strip_plain_text_markdown(
    text: str,
    *,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
    resolve_snowflakes: bool = False,
) -> str:
    """Strip common Discord markdown tokens, links, and mentions for plain-text previews."""
    has_context = resolve_snowflakes or any(
        ctx is not None
        for ctx in (guild, bot, channel_names, user_names, role_names)
    )
    if has_context:
        cleaned = _MARKDOWN_LINK_RE.sub(r"\1", str(text or ""))
        cleaned = _PUSH_PREVIEW_MD_TOKENS_KEEP_CHANNEL_RE.sub("", cleaned)
        cleaned = resolve_snowflakes_for_push_preview(
            cleaned,
            guild=guild,
            bot=bot,
            channel_names=channel_names,
            user_names=user_names,
            role_names=role_names,
        )
        return " ".join(cleaned.split())

    cleaned = _DISCORD_MENTION_RE.sub(" ", str(text or ""))
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _PUSH_PREVIEW_MD_TOKENS_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def build_checklist_push_preview(
    tracker: ChecklistTracker,
    title: str = "",
    *,
    target: Any = None,
    guild: Any = None,
    bot: Any = None,
    channel_names: dict[int, str] | None = None,
    user_names: dict[int, str] | None = None,
    role_names: dict[int, str] | None = None,
) -> str:
    """Build a concise plain-text notification preview (<=120 chars) for a checklist card."""
    if target is not None and (guild is None or bot is None):
        target_guild, target_client = _extract_target_guild_and_client(target)
        if guild is None:
            guild = target_guild
        if bot is None:
            bot = target_client

    has_context = any(
        ctx is not None
        for ctx in (target, guild, bot, channel_names, user_names, role_names)
    )
    strip_kw: dict[str, Any] = {
        "guild": guild,
        "bot": bot,
        "channel_names": channel_names,
        "user_names": user_names,
        "role_names": role_names,
        "resolve_snowflakes": has_context,
    }

    if tracker.steps:
        raw_focus = next(
            (s.title for s in tracker.steps if s.status == "in_progress"),
            tracker.steps[0].title,
        )
        focus = _strip_plain_text_markdown(raw_focus, **strip_kw)
        if not focus and isinstance(title, str) and title.strip():
            focus = _strip_plain_text_markdown(sanitize_checklist_title(title), **strip_kw)
    else:
        if not isinstance(title, str) or not title.strip():
            return ""
        focus = _strip_plain_text_markdown(sanitize_checklist_title(title), **strip_kw)

    if not focus:
        return ""

    prefix = "Working on: "
    suffix = f" ({tracker.total_count} steps)" if tracker.total_count > 1 else ""
    max_total = 120
    budget = max_total - len(prefix) - len(suffix)
    if budget <= 0:
        return _truncate_text(f"{prefix}{focus}{suffix}", max_total)
    return f"{prefix}{_truncate_text(focus, budget)}{suffix}"


def build_checklist_layout_view(
    tracker: ChecklistTracker,
    title: str,
    current_action: str = "",
    now: float | None = None,
    *,
    state_override: str | None = None,
    accent_color_override: int | None = None,
    pause_spinners: bool = False,
    avatar_url: str | None = None,
) -> discord.ui.LayoutView:
    """Build a Discord Components V2 `LayoutView` checklist card within V2 payload limits."""
    ts = float(now) if now is not None else time.time()
    state_label, accent_color = _resolve_state_presentation(
        tracker,
        state_override=state_override,
        accent_color_override=accent_color_override,
    )

    def _assemble_view(
        action_max: int,
        step_max: int,
        max_steps: int,
        allow_dividers: bool,
    ) -> discord.ui.LayoutView:
        children: list[discord.ui.Item[Any]] = []

        visible_steps = tracker.steps[:max_steps] if max_steps > 0 else []
        if not tracker.steps:
            if tracker.finalized:
                summary_line = (
                    "-# Task failed."
                    if tracker.final_state == "failed"
                    else (
                        "-# Task timed out."
                        if tracker.final_state == "timed_out"
                        else "-# Task completed."
                    )
                )
                children.append(discord.ui.TextDisplay(content=summary_line))
            else:
                children.append(discord.ui.TextDisplay(content="-# Waiting for steps..."))
        else:
            include_step_dividers = (
                allow_dividers and 1 < len(visible_steps) <= MAX_STEP_DIVIDERS_THRESHOLD
            )
            for idx, step in enumerate(visible_steps):
                children.append(
                    discord.ui.TextDisplay(
                        content=_format_step_line(
                            step,
                            step_title_max=step_max,
                            fallback_now=ts,
                            pause_spinners=pause_spinners,
                        )
                    )
                )
                if include_step_dividers and idx < len(visible_steps) - 1:
                    children.append(
                        discord.ui.Separator(
                            visible=True, spacing=discord.SeparatorSpacing.small
                        )
                    )

            overflow = len(tracker.steps) - len(visible_steps)
            if overflow > 0:
                suffix = "step" if overflow == 1 else "steps"
                children.append(
                    discord.ui.TextDisplay(content=f"-# … and {overflow} more {suffix}")
                )

        safe_action = _truncate_text(current_action, action_max) if current_action else ""
        show_action = bool(safe_action) and (
            state_override is not None
            or (not tracker.finalized and not tracker.explicit_mode)
        )
        if show_action:
            children.append(discord.ui.TextDisplay(content=f"-# {safe_action}"))

        children.append(
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)
        )

        progress_part = (
            f" · {tracker.done_count}/{tracker.total_count}"
            if tracker.total_count > 1
            else ""
        )
        total_dur = format_step_duration(tracker.elapsed_seconds(ts))
        if tracker.finalized:
            finish_epoch = (
                int(float(tracker.finalized_at))
                if tracker.finalized_at is not None
                else int(ts)
            )
            footer = (
                f"-# {state_label}{progress_part} · "
                f"Finished <t:{finish_epoch}:t> · Duration {total_dur}"
            )
        else:
            footer = f"-# {state_label}{progress_part} · Elapsed {total_dur}"
        children.append(discord.ui.TextDisplay(content=footer))

        container = discord.ui.Container(*children, accent_color=accent_color)
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        return view

    def _fits_v2_limits(candidate: discord.ui.LayoutView) -> bool:
        return (
            candidate.content_length() <= MAX_V2_CONTENT_CHARS
            and _count_v2_components(candidate) <= MAX_V2_COMPONENTS
        )

    step_cap = min(MAX_RENDERED_STEPS, len(tracker.steps)) if tracker.steps else 0
    budgets = ((120, 180), (90, 110), (60, 50), (40, 30))

    for action_max, step_max in budgets:
        view = _assemble_view(action_max, step_max, step_cap, allow_dividers=True)
        if _fits_v2_limits(view):
            return view

    for max_steps in range(step_cap, -1, -1):
        for action_max, step_max in budgets:
            view = _assemble_view(action_max, step_max, max_steps, allow_dividers=False)
            if _fits_v2_limits(view):
                return view

    return _assemble_view(40, 30, 0, allow_dividers=False)


def build_interrupted_checklist_view(
    title: str,
    reason: str = "Interrupted by restart",
    now: float | None = None,
    avatar_url: str | None = None,
) -> discord.ui.LayoutView:
    """Build a standalone Components V2 LayoutView marking an active checklist card as interrupted."""
    ts = float(now) if now is not None else time.time()
    safe_reason = _truncate_text(reason or "Interrupted by restart", 180)
    epoch = int(ts)
    children: list[discord.ui.Item[Any]] = [
        discord.ui.TextDisplay(content=f"⚠️ {safe_reason}"),
        discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        discord.ui.TextDisplay(content=f"-# Interrupted · <t:{epoch}:t>"),
    ]
    container = discord.ui.Container(*children, accent_color=ACCENT_COLOR_INTERRUPTED)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


class ChecklistCardController:
    """Async lifecycle manager for posting, throttling, migrating, steering, and finalizing a V2 checklist card."""

    def __init__(
        self,
        title: str | None = None,
        *,
        prompt: str | None = None,
        enabled: bool = True,
        min_edit_interval: float = 1.5,
        turn_start_time: float | None = None,
        tracker: ChecklistTracker | None = None,
        message: Any | None = None,
        inherited_steps: list[ChecklistStep] | None = None,
        avatar_url: str | None = None,
        tick_interval: float | None = 5.0,
        max_tick_duration: float = 1800.0,
        push_preview_enabled: bool = True,
    ) -> None:
        self.title: str = sanitize_checklist_title(title, prompt=prompt)
        self._suppressed_by_envelope: bool = is_internal_silent_envelope(prompt)
        self.enabled: bool = bool(enabled) and not self._suppressed_by_envelope
        self.min_edit_interval: float = max(0.0, float(min_edit_interval))
        self.tracker: ChecklistTracker = (
            tracker if tracker is not None else ChecklistTracker(turn_start_time=turn_start_time)
        )
        self.message: Any | None = message
        self._inherited_steps: list[ChecklistStep] = _clone_steps(inherited_steps)
        self._needs_adopted_sync: bool = message is not None
        self.avatar_url: str | None = _normalize_http_url(avatar_url)
        self.last_edit_time: float = 0.0
        self._last_rendered_sig: tuple[Any, ...] | None = None
        if tick_interval is None:
            self.tick_interval: float | None = None
        else:
            tick_val = float(tick_interval)
            self.tick_interval = tick_val if (math.isfinite(tick_val) and tick_val > 0.0) else None
        max_dur_val = float(max_tick_duration)
        self.max_tick_duration: float = (
            max(0.0, max_dur_val) if math.isfinite(max_dur_val) else 1800.0
        )
        self._edit_lock: asyncio.Lock = asyncio.Lock()
        self._tick_task: asyncio.Task[None] | None = None
        self._last_current_action: str = ""
        self.push_preview_enabled: bool = bool(push_preview_enabled)

    def set_enabled(self, enabled: bool) -> None:
        """Update controller enablement while preserving silent-envelope suppression."""
        self.enabled = bool(enabled) and not self._suppressed_by_envelope
        if not self.enabled:
            self._cancel_tick_task_nowait()

    def _cancel_tick_task_nowait(self) -> asyncio.Task[None] | None:
        """Detach and cancel any active background tick task without awaiting."""
        task = self._tick_task
        self._tick_task = None
        if task is None or task.done():
            return None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is current:
            return None
        task.cancel()
        return task

    async def _await_cancelled_task(self, task: asyncio.Task[None] | None) -> None:
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _stop_tick_loop(self) -> None:
        """Cancel and await any active background tick task outside `_edit_lock`."""
        await self._await_cancelled_task(self._cancel_tick_task_nowait())

    def _ensure_tick_loop(self) -> None:
        """Start the periodic elapsed-time tick task when a live card is active."""
        if (
            not self.enabled
            or self.message is None
            or self.tracker.finalized
            or not self.tracker.steps
            or self.tick_interval is None
            or self.tick_interval <= 0.0
            or self.max_tick_duration <= 0.0
        ):
            return
        if self._tick_task is not None and not self._tick_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._tick_task = loop.create_task(self._tick_loop())

    async def _tick_loop(self) -> None:
        """Periodically refresh active checklist elapsed durations until stopped or expired."""
        started_monotonic = time.monotonic()
        interval = self.tick_interval
        if interval is None or interval <= 0.0:
            return
        try:
            while True:
                await asyncio.sleep(interval)
                if not self.enabled or self.message is None or self.tracker.finalized:
                    break
                if (time.monotonic() - started_monotonic) >= self.max_tick_duration:
                    break
                try:
                    await self.tick()
                except _DISCORD_OP_ERRORS as exc:
                    logger.debug("Checklist card background tick failed: %s", exc)
        finally:
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if self._tick_task is current:
                self._tick_task = None

    async def tick(self, now: float | None = None) -> bool:
        """Refresh the live checklist card in-place so elapsed durations stay current."""
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            if (
                not self.enabled
                or self.message is None
                or self.tracker.finalized
                or not self.tracker.steps
            ):
                return False
            if (ts - self.last_edit_time) < self.min_edit_interval:
                return False

            view = build_checklist_layout_view(
                self.tracker,
                self.title,
                current_action=self._last_current_action,
                now=ts,
                avatar_url=self.avatar_url,
            )
            try:
                await self.message.edit(view=view)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card tick edit failed: %s", exc)
                return False

            self.last_edit_time = ts
            return True

    def _current_signature(self, current_action: str) -> tuple[Any, ...]:
        normalized_action = (
            ""
            if self.tracker.explicit_mode
            else (current_action.strip() if current_action else "")
        )
        return (
            self.title,
            tuple((s.title, s.status) for s in self.tracker.steps),
            normalized_action,
            self.tracker.finalized,
            self.tracker.final_state,
        )

    def ingest_event(self, event: dict[str, Any], now: float | None = None) -> bool:
        """Ingest a stream-json event; returns True if checklist state changed."""
        if not self.enabled:
            return False
        steps = extract_update_steps_payload(event)
        if not steps:
            return False
        return self.tracker.apply_steps(steps, now=now)

    def should_render(self, now: float | None = None) -> bool:
        """Return True when the checklist card is enabled and has explicit steps to render."""
        return bool(self.enabled and self.tracker.steps)

    async def _send_via_target(self, target: Any, *args: Any, **kwargs: Any) -> Any | None:
        if target is None:
            return None
        if hasattr(target, "reply") and callable(target.reply):
            try:
                return await target.reply(*args, **kwargs)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card reply failed; falling back to send: %s", exc)
        if hasattr(target, "send") and callable(target.send):
            try:
                return await target.send(*args, **kwargs)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card send failed: %s", exc)
                return None
        return None

    async def _send_initial_card(
        self,
        target: Any,
        view: discord.ui.LayoutView,
        preview_text: str | None = None,
    ) -> Any | None:
        if target is None:
            return None

        preview = (
            preview_text
            if preview_text is not None
            else (
                build_checklist_push_preview(self.tracker, self.title, target=target)
                if self.push_preview_enabled
                else ""
            )
        )
        if self.push_preview_enabled and preview:
            sent_msg = await self._send_via_target(target, preview)
            if sent_msg is None:
                return None
            try:
                try:
                    await sent_msg.edit(
                        content=None,
                        embeds=[],
                        attachments=[],
                        view=view,
                    )
                except TypeError:
                    await sent_msg.edit(view=view)
                return sent_msg
            except _DISCORD_OP_ERRORS as exc:
                logger.debug(
                    "Checklist push preview upgrade failed; deleting preview and sending V2 directly: %s",
                    exc,
                )
                if hasattr(sent_msg, "delete") and callable(sent_msg.delete):
                    try:
                        await sent_msg.delete()
                    except _DISCORD_OP_ERRORS as del_exc:
                        logger.debug("Failed deleting un-upgraded preview message: %s", del_exc)
                return await self._send_via_target(target, view=view)

        return await self._send_via_target(target, view=view)

    async def sync_card(
        self,
        target: Any,
        status_msg: Any | None = None,
        current_action: str = "",
        force: bool = False,
        now: float | None = None,
    ) -> tuple[bool, bool]:
        """Post or edit the live Components V2 checklist card.

        Returns `(updated, consumed_status_msg)`.
        """
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            if not self.should_render(now=ts):
                return False, False

            self._last_current_action = current_action

            if self.message is None:
                view = build_checklist_layout_view(
                    self.tracker,
                    self.title,
                    current_action=current_action,
                    now=ts,
                    avatar_url=self.avatar_url,
                )
                preview_text = (
                    build_checklist_push_preview(
                        self.tracker, self.title, target=target
                    )
                    if self.push_preview_enabled
                    else ""
                )
                sent_msg = await self._send_initial_card(
                    target, view, preview_text=preview_text
                )
                if sent_msg is None:
                    return False, False

                self.message = sent_msg
                self.last_edit_time = ts
                self._last_rendered_sig = self._current_signature(current_action)

                consumed_status_msg = False
                if status_msg is not None:
                    if hasattr(status_msg, "delete") and callable(status_msg.delete):
                        try:
                            await status_msg.delete()
                        except _DISCORD_OP_ERRORS as exc:
                            logger.debug("Failed deleting replaced status_msg: %s", exc)
                    consumed_status_msg = True

                self._ensure_tick_loop()
                return True, consumed_status_msg

            bypass_throttle = force or self._needs_adopted_sync
            if not bypass_throttle and (ts - self.last_edit_time) < self.min_edit_interval:
                self._ensure_tick_loop()
                return False, False

            sig = self._current_signature(current_action)
            if not bypass_throttle and sig == self._last_rendered_sig:
                self._ensure_tick_loop()
                return False, False

            view = build_checklist_layout_view(
                self.tracker,
                self.title,
                current_action=current_action,
                now=ts,
                avatar_url=self.avatar_url,
            )
            try:
                await self.message.edit(view=view)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card edit failed: %s", exc)
                self._ensure_tick_loop()
                return False, False

            was_adopted_sync = self._needs_adopted_sync
            self._needs_adopted_sync = False
            self.last_edit_time = ts
            self._last_rendered_sig = sig

            consumed_status_msg = False
            if was_adopted_sync and status_msg is not None:
                if hasattr(status_msg, "delete") and callable(status_msg.delete):
                    try:
                        await status_msg.delete()
                    except _DISCORD_OP_ERRORS as exc:
                        logger.debug("Failed deleting replaced status_msg: %s", exc)
                consumed_status_msg = True

            self._ensure_tick_loop()
            return True, consumed_status_msg

    def _build_transition_view(
        self,
        *,
        state_override: str,
        accent_color_override: int,
        action_note: str,
        ts: float,
    ) -> discord.ui.LayoutView:
        steps_for_view = self.tracker.steps or self._inherited_steps
        view_tracker = (
            self.tracker
            if self.tracker.steps
            else ChecklistTracker(
                turn_start_time=self.tracker.turn_start_time,
                steps=_clone_steps(steps_for_view),
                explicit_mode=bool(steps_for_view),
            )
        )
        return build_checklist_layout_view(
            view_tracker,
            self.title,
            current_action=action_note,
            now=ts,
            state_override=state_override,
            accent_color_override=accent_color_override,
            pause_spinners=True,
            avatar_url=self.avatar_url,
        )

    async def prepare_for_steering(
        self,
        note: str = "Updating plan with new instructions…",
        now: float | None = None,
    ) -> tuple[Any | None, list[ChecklistStep]]:
        """Pause spinners in-place with an 'Updating Plan' state and release message ownership."""
        await self._stop_tick_loop()
        raced_task: asyncio.Task[None] | None = None
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            msg = self.message
            steps = _clone_steps(self.tracker.steps or self._inherited_steps)
            self.message = None
            self._needs_adopted_sync = False
            self.last_edit_time = 0.0
            self._last_rendered_sig = None
            raced_task = self._cancel_tick_task_nowait()

            if msg is not None:
                view = self._build_transition_view(
                    state_override="Updating Plan",
                    accent_color_override=ACCENT_COLOR_ACTIVE,
                    action_note=note,
                    ts=ts,
                )
                try:
                    await msg.edit(view=view)
                except _DISCORD_OP_ERRORS as exc:
                    logger.debug("Checklist card steering prepare edit failed: %s", exc)
        await self._await_cancelled_task(raced_task)
        return msg, steps

    async def prepare_for_retry(
        self,
        reason: str = "Retrying…",
        now: float | None = None,
    ) -> Any | None:
        """Pause spinners in-place with a 'Retrying' state and release message ownership."""
        await self._stop_tick_loop()
        raced_task: asyncio.Task[None] | None = None
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            msg = self.message
            self.message = None
            self._needs_adopted_sync = False
            self.last_edit_time = 0.0
            self._last_rendered_sig = None
            raced_task = self._cancel_tick_task_nowait()

            if msg is not None:
                view = self._build_transition_view(
                    state_override="Retrying",
                    accent_color_override=ACCENT_COLOR_RETRY,
                    action_note=reason,
                    ts=ts,
                )
                try:
                    await msg.edit(view=view)
                except _DISCORD_OP_ERRORS as exc:
                    logger.debug("Checklist card retry prepare edit failed: %s", exc)
        await self._await_cancelled_task(raced_task)
        return msg

    async def detach_for_thread_migration(
        self,
        now: float | None = None,
        note: str = "Continued in thread",
    ) -> bool:
        """Update the root-channel card to a paused/migrated state and clear `self.message`.

        Keeps `self.tracker` active so the next `sync_card(thread)` posts a fresh card.
        """
        await self._stop_tick_loop()
        raced_task: asyncio.Task[None] | None = None
        result = False
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            old_msg = self.message
            self.message = None
            self._needs_adopted_sync = False
            self.last_edit_time = 0.0
            self._last_rendered_sig = None
            raced_task = self._cancel_tick_task_nowait()

            if old_msg is not None:
                view = build_checklist_layout_view(
                    self.tracker,
                    self.title,
                    current_action=note,
                    now=ts,
                    state_override="Continued in Thread",
                    accent_color_override=ACCENT_COLOR_MIGRATED,
                    pause_spinners=True,
                    avatar_url=self.avatar_url,
                )
                try:
                    await old_msg.edit(view=view)
                    result = True
                except _DISCORD_OP_ERRORS as exc:
                    logger.debug("Checklist card migration edit failed: %s", exc)
        await self._await_cancelled_task(raced_task)
        return result

    async def finalize(
        self,
        failed: bool = False,
        timed_out: bool = False,
        now: float | None = None,
    ) -> bool:
        """Finalize tracker state and force a final Components V2 card edit."""
        await self._stop_tick_loop()
        raced_task: asyncio.Task[None] | None = None
        result = False
        async with self._edit_lock:
            ts = float(now) if now is not None else time.time()
            if self.message is None:
                if self.enabled and self.tracker.steps:
                    self.tracker.finalize(now=ts, failed=failed, timed_out=timed_out)
                raced_task = self._cancel_tick_task_nowait()
            else:
                if not self.tracker.steps and self._inherited_steps:
                    self.tracker.steps = _clone_steps(self._inherited_steps)
                    self.tracker.explicit_mode = True

                self.tracker.finalize(now=ts, failed=failed, timed_out=timed_out)
                raced_task = self._cancel_tick_task_nowait()

                view = build_checklist_layout_view(
                    self.tracker,
                    self.title,
                    current_action="",
                    now=ts,
                    avatar_url=self.avatar_url,
                )
                try:
                    await self.message.edit(view=view)
                    self._needs_adopted_sync = False
                    self.last_edit_time = ts
                    self._last_rendered_sig = self._current_signature("")
                    result = True
                except _DISCORD_OP_ERRORS as exc:
                    logger.debug("Checklist card final edit failed: %s", exc)
        await self._await_cancelled_task(raced_task)
        return result
