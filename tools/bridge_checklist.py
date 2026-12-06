"""
bridge_checklist.py — Discord Components V2 Live Subtask Checklist Tracker & Card Renderer.

Decoupled from Discord bridge globals for clean unit testability. Intercepts AGY's
`update_steps` tool payloads from `agy --output-format=stream-json`, tracks per-step
timing and completion state, and renders a live-updating Components V2 `LayoutView` card.
"""

from __future__ import annotations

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

from tools.bridge_formatting import generate_concise_thread_title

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

MAX_RENDERED_STEPS: int = 12
MAX_V2_COMPONENTS: int = 40
MAX_V2_CONTENT_CHARS: int = 3800
MAX_STEP_DIVIDERS_THRESHOLD: int = 8

_IGNORED_AUTO_STEP_LABELS: frozenset[str] = frozenset(
    {
        "processing",
        "drafting response",
        "finalizing output",
        "updating task checklist",
    }
)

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
    "[USER MID-TURN STEERING UPDATE]",
    "[ORIGINAL IN-FLIGHT TASK",
    "[NEW DIRECTIVE RECEIVED MID-TURN]",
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

    steering_matches = list(
        re.finditer(r"\[NEW DIRECTIVE RECEIVED MID-TURN\]:", source)
    )
    marker_matches = list(
        re.finditer(r"(?:\[CURRENT USER PROMPT\]:|--- END [^\r\n]*?---)", source)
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


def _clean_auto_step_label(label: Any) -> str:
    """Normalize an implicit tool-call action label; return '' for empty/generic labels."""
    if not isinstance(label, str):
        return ""
    cleaned = " ".join(label.split())
    while cleaned.endswith(("...", "…")):
        if cleaned.endswith("..."):
            cleaned = cleaned[:-3].strip()
        else:
            cleaned = cleaned[:-1].strip()
    if not cleaned or cleaned.casefold() in _IGNORED_AUTO_STEP_LABELS:
        return ""
    return cleaned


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

    def record_auto_step(self, label: str, now: float | None = None) -> bool:
        """Record an implicit tool-call step when explicit `update_steps` has not been used."""
        if self.finalized or self.explicit_mode:
            return False

        clean_label = _clean_auto_step_label(label)
        if not clean_label:
            return False

        if (
            self.steps
            and self.steps[-1].status == "in_progress"
            and self.steps[-1].title.casefold() == clean_label.casefold()
        ):
            return False

        ts = float(now) if now is not None else time.time()
        for existing in self.steps:
            if existing.status == "in_progress":
                existing.status = "done"
                if existing.started_at is None:
                    existing.started_at = ts
                existing.completed_at = ts

        new_step = ChecklistStep(
            title=clean_label,
            status="in_progress",
            started_at=ts,
            completed_at=None,
        )
        if len(self.steps) >= MAX_RENDERED_STEPS:
            self.steps[-1] = new_step
        else:
            self.steps.append(new_step)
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
                    "title": raw_title.strip(),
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
    title = _truncate_text(step.title, step_title_max)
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
        started_ts = int(step.started_at if step.started_at is not None else fallback_now)
        return f"🔄 **{title}**\n-# started <t:{started_ts}:R>"

    if status == "failed":
        if step.started_at is not None and step.completed_at is not None:
            dur = format_step_duration(max(0.0, step.completed_at - step.started_at))
        else:
            dur = "0s"
        return f"❌ **{title}** · *{dur}*"

    if status == "skipped":
        return f"⏭️ ~~{title}~~"

    return f"○ {title}"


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
    valid_avatar_url = _normalize_http_url(avatar_url)

    def _assemble_view(title_max: int, action_max: int, step_max: int) -> discord.ui.LayoutView:
        safe_title = _truncate_text(title or "General Task Execution", title_max)
        safe_action = _truncate_text(current_action, action_max) if current_action else ""

        header_status = (
            f"-# {state_label}"
            if tracker.total_count == 1
            else f"-# {state_label} · {tracker.done_count} of {tracker.total_count} completed"
        )
        header_lines = [
            f"## {safe_title}",
            header_status,
        ]
        show_action = bool(safe_action) and (
            state_override is not None
            or (not tracker.finalized and not tracker.explicit_mode)
        )
        if show_action:
            header_lines.append(f"-# {safe_action}")

        header_display = discord.ui.TextDisplay(content="\n".join(header_lines))
        header_item: discord.ui.Item[Any]
        if valid_avatar_url is not None:
            header_item = discord.ui.Section(
                header_display,
                accessory=discord.ui.Thumbnail(media=valid_avatar_url),
            )
        else:
            header_item = header_display

        children: list[discord.ui.Item[Any]] = [
            header_item,
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        visible_steps = tracker.steps[:MAX_RENDERED_STEPS]
        if not visible_steps:
            children.append(discord.ui.TextDisplay(content="-# Waiting for steps..."))
        else:
            include_step_dividers = 1 < len(visible_steps) <= MAX_STEP_DIVIDERS_THRESHOLD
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

        children.append(
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small)
        )

        if tracker.finalized:
            finish_epoch = (
                int(float(tracker.finalized_at))
                if tracker.finalized_at is not None
                else int(ts)
            )
            total_dur = format_step_duration(tracker.elapsed_seconds(ts))
            footer = f"-# Finished <t:{finish_epoch}:t> · Duration {total_dur}"
        else:
            start_epoch = int(tracker.turn_start_time)
            footer = f"-# Started <t:{start_epoch}:R>"
        children.append(discord.ui.TextDisplay(content=footer))

        container = discord.ui.Container(*children, accent_color=accent_color)
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        return view

    for title_max, action_max, step_max in (
        (120, 120, 180),
        (90, 90, 110),
        (60, 60, 50),
    ):
        view = _assemble_view(title_max, action_max, step_max)
        if view.content_length() <= MAX_V2_CONTENT_CHARS:
            return view

    return _assemble_view(40, 40, 30)


class ChecklistCardController:
    """Async lifecycle manager for posting, throttling, migrating, and finalizing a V2 checklist card."""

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
        avatar_url: str | None = None,
        allow_auto_tool_steps: bool = False,
        auto_activate_min_steps: int = 3,
        auto_activate_min_seconds: float = 8.0,
        auto_activate_min_steps_with_time: int = 2,
    ) -> None:
        self.title: str = sanitize_checklist_title(title, prompt=prompt)
        self.enabled: bool = bool(enabled) and not is_internal_silent_envelope(prompt)
        self.allow_auto_tool_steps: bool = bool(allow_auto_tool_steps)
        self.min_edit_interval: float = max(0.0, float(min_edit_interval))
        self.tracker: ChecklistTracker = (
            tracker if tracker is not None else ChecklistTracker(turn_start_time=turn_start_time)
        )
        self.message: Any | None = message
        self.avatar_url: str | None = _normalize_http_url(avatar_url)
        self.auto_activate_min_steps: int = max(1, int(auto_activate_min_steps))
        self.auto_activate_min_seconds: float = max(0.0, float(auto_activate_min_seconds))
        self.auto_activate_min_steps_with_time: int = max(
            1, int(auto_activate_min_steps_with_time)
        )
        self.last_edit_time: float = 0.0
        self._last_rendered_sig: tuple[Any, ...] | None = None

    def _current_signature(self, current_action: str) -> tuple[Any, ...]:
        normalized_action = (
            ""
            if self.tracker.explicit_mode
            else (current_action.strip() if current_action else "")
        )
        return (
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

    def ingest_tool_action(self, action_label: str, now: float | None = None) -> bool:
        """Record an implicit tool-call step when opted in and explicit `update_steps` is unused."""
        if not self.enabled or not self.allow_auto_tool_steps or self.tracker.explicit_mode:
            return False
        return self.tracker.record_auto_step(action_label, now=now)

    def should_render(self, now: float | None = None) -> bool:
        """Return True when the checklist card meets explicit or opted-in auto-render gates."""
        if not self.enabled or not self.tracker.steps:
            return False
        if self.tracker.explicit_mode or self.message is not None:
            return True
        if not self.allow_auto_tool_steps:
            return False
        ts = float(now) if now is not None else time.time()
        step_count = len(self.tracker.steps)
        if step_count >= self.auto_activate_min_steps:
            return True
        return (
            step_count >= self.auto_activate_min_steps_with_time
            and (ts - self.tracker.turn_start_time) >= self.auto_activate_min_seconds
        )

    async def _send_initial_card(
        self, target: Any, view: discord.ui.LayoutView
    ) -> Any | None:
        if target is None:
            return None
        if hasattr(target, "reply") and callable(target.reply):
            try:
                return await target.reply(view=view)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card reply failed; falling back to send: %s", exc)
        if hasattr(target, "send") and callable(target.send):
            try:
                return await target.send(view=view)
            except _DISCORD_OP_ERRORS as exc:
                logger.debug("Checklist card send failed: %s", exc)
                return None
        return None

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
        ts = float(now) if now is not None else time.time()
        if not self.should_render(now=ts):
            return False, False

        if self.message is None:
            view = build_checklist_layout_view(
                self.tracker,
                self.title,
                current_action=current_action,
                now=ts,
                avatar_url=self.avatar_url,
            )
            sent_msg = await self._send_initial_card(target, view)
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

            return True, consumed_status_msg

        if not force and (ts - self.last_edit_time) < self.min_edit_interval:
            return False, False

        sig = self._current_signature(current_action)
        if not force and sig == self._last_rendered_sig:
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
            return False, False

        self.last_edit_time = ts
        self._last_rendered_sig = sig
        return True, False

    async def detach_for_thread_migration(
        self,
        now: float | None = None,
        note: str = "Continued in thread",
    ) -> bool:
        """Update the root-channel card to a paused/migrated state and clear `self.message`.

        Keeps `self.tracker` active so the next `sync_card(thread)` posts a fresh card.
        """
        ts = float(now) if now is not None else time.time()
        old_msg = self.message
        self.message = None
        self.last_edit_time = 0.0
        self._last_rendered_sig = None

        if old_msg is None:
            return False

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
            return True
        except _DISCORD_OP_ERRORS as exc:
            logger.debug("Checklist card migration edit failed: %s", exc)
            return False

    async def finalize(
        self,
        failed: bool = False,
        timed_out: bool = False,
        now: float | None = None,
    ) -> bool:
        """Finalize tracker state and force a final Components V2 card edit."""
        if not self.enabled or not self.tracker.steps:
            return False

        ts = float(now) if now is not None else time.time()
        self.tracker.finalize(now=ts, failed=failed, timed_out=timed_out)

        if self.message is None:
            return False

        view = build_checklist_layout_view(
            self.tracker,
            self.title,
            current_action="",
            now=ts,
            avatar_url=self.avatar_url,
        )
        try:
            await self.message.edit(view=view)
        except _DISCORD_OP_ERRORS as exc:
            logger.debug("Checklist card final edit failed: %s", exc)
            return False

        self.last_edit_time = ts
        self._last_rendered_sig = self._current_signature("")
        return True
