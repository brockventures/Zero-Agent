# ruff: noqa: BLE001, I001, RUF051, S110, SIM102, SIM114, UP035, UP041, UP045
"""
bridge_engine.py — Shared Execution Engine & Turn Coordination Core for Zero Discord Bridge.

Unifies common execution lifecycle logic between:
- Dynamic PTY turns (tools/bridge_runner.py)
- Persistent channel daemons (tools/bridge_daemons.py)

Responsibilities:
1. Thread Escalation: Migrates long-running root turns to Discord threads cleanly.
2. Wedge & Stall Detection: Probes process tree wait-states on extended silence.
3. Stream Event Handling: Parses stream-json events, updates status previews, tracks completion.
4. Turn Recovery: Harvests on-disk transcripts and formats structured diagnostic beacons.
5. Persistent Stream Loop: Unified asynchronous stream reading for worker daemons.
6. Process & Beacon Teardown: Clean de-registration and idle beacon restoration.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import discord

from tools.bridge_checklist import ChecklistCardController
from tools.bridge_formatting import format_for_discord, generate_concise_thread_title
from tools.bridge_safety import classify_outbound_response, is_internal_cli_leak, is_silence_sentinel
from tools.bridge_stream import (
    AgyStreamParser,
    check_transcript_turn_status,
    format_agy_error_message,
    format_command_preview,
    harvest_transcript_response,
    parse_agy_error,
)
from tools.bridge_pipeline import TurnTimer
from tools.bridge_state import (
    TARGET_CHANNEL_ID,
    clear_channel_session_id,
    clear_in_flight,
    get_runtime_rules,
    is_home_channel,
    is_excluded_channel,
    set_channel_session_id,
    update_beacon,
    update_in_flight_checklist_msg,
)
from tools.process_probe import diagnose_process_tree, reap_wedged_child_subprocesses
from tools.bridge_steering import purge_channel_steers

_STALE_WAIT_NARRATION_PHRASES: tuple[str, ...] = (
    "waiting for",
    "in the background",
    "pausing tool calls",
    "will wait for it",
    "launched the",
)


def _is_stale_wait_narration(text: Optional[str]) -> bool:
    """Return True for short (< 160 char) stale intermediate wait narration."""
    if not text or not isinstance(text, str):
        return False
    low = text.strip().lower()
    return len(low) < 160 and any(phrase in low for phrase in _STALE_WAIT_NARRATION_PHRASES)

# Global active process map: channel_id -> subprocess.Popen
channel_active_procs: dict[int, Any] = {}

# Global active prompt map: channel_id -> prompt string (for mid-turn steering preservation)
channel_active_prompts: dict[int, str] = {}

# Global active reply target map: channel_id -> Message/Thread/Channel (for mid-turn steering preservation)
channel_active_reply_targets: dict[int, Any] = {}

# Global steering tracking: channel/thread IDs actively being steered mid-turn
steering_channels: set[int] = set()

# Global steered checklist handoff stash:
# channel_id -> {"message": discord.Message, "steps": list[ChecklistStep], "title": str, "ts": float}
channel_steered_checklist_cards: dict[int, dict[str, Any]] = {}

# Global turn-phase map for hybrid steering routing:
# channel_id -> {"phase": str, "tool_name": Optional[str], "updated_at": float}
channel_turn_phases: dict[int, dict[str, Any]] = {}


def set_channel_turn_phase(
    channel_id: int, phase: str, tool_name: Optional[str] = None
) -> None:
    """Record the current execution phase for an active channel turn."""
    channel_turn_phases[int(channel_id)] = {
        "phase": str(phase),
        "tool_name": tool_name,
        "updated_at": time.time(),
    }


def get_channel_turn_phase(channel_id: int) -> str:
    """Return the current turn phase for a channel (or 'unknown' if unset)."""
    entry = channel_turn_phases.get(int(channel_id))
    if not isinstance(entry, dict):
        return "unknown"
    return str(entry.get("phase") or "unknown")


def clear_channel_turn_phase(channel_id: Optional[int]) -> None:
    """Clear the recorded turn phase for a channel."""
    if channel_id is not None:
        channel_turn_phases.pop(int(channel_id), None)

# Global active presence map:
# channel_id -> {"channel_name": str, "verb": str, "general_verb": str, "started_at": float}
channel_active_presence: dict[int, dict[str, Any]] = {}

GENERAL_ACTIVITY_VERBS: tuple[str, ...] = (
    "Crunching",
    "Scheming",
    "Tinkering",
    "Cooking",
    "Spelunking",
    "Wrenching",
    "Dissecting",
    "Synthesizing",
    "Overclocking",
    "Debugging",
)

CHANNEL_ACTIVITY_VERBS: dict[str, tuple[str, ...]] = {
    "3d-print": ("Slicing", "Extruding", "Modeling", "Calibrating", "Tinkering"),
    "shopping": ("Scouting", "Comparing", "Sourcing", "Vetting", "Auditing"),
    "finances": ("Auditing", "Reconciling", "Modeling", "Analyzing", "Crunching"),
    "homelab": ("Wrenching", "Routing", "Probing", "Tuning", "Overclocking", "Spelunking"),
    "home-assistant": ("Automating", "Wiring", "Tuning", "Orchestrating", "Tinkering"),
    "steam-deck": ("Modding", "Tinkering", "Optimizing", "Overclocking"),
    "projects": ("Architecting", "Shipping", "Building", "Refactoring", "Synthesizing"),
    "zero-ops": ("Wrenching", "Orchestrating", "Scheming", "Tinkering", "Dissecting", "Tuning"),
    "forge": ("Forging", "Building", "Compiling", "Verifying", "Shipping"),
    "vault": ("Encrypting", "Auditing", "Indexing", "Securing", "Dissecting"),
    "brock-house": ("Coordinating", "Planning", "Organizing", "Tinkering"),
    "the-banana-stand": ("Deliberating", "Scheming", "Coordinating", "Arbitrating", "Synthesizing"),
    "agora": ("Trading", "Hedging", "Arbitraging", "Scheming", "Crunching"),
    "debug-huddle": ("Debugging", "Dissecting", "Tracing", "Spelunking"),
    "side-project": ("Prototyping", "Hacking", "Building", "Scheming", "Tinkering"),
    "mirrormere": ("Pondering", "Reflecting", "Spelunking", "Synthesizing"),
    "lounge": ("Riffing", "Bantering", "Cooking", "Scheming"),
}

_last_picked_verb: Optional[str] = None


def resolve_channel_label(reply_target: Any = None, fallback_name: str = "") -> str:
    """Resolve a clean channel display name (without leading '#') from a Discord message, thread, or channel."""
    ch = None
    if reply_target is not None:
        ch_attr = getattr(reply_target, "channel", None)
        ch = ch_attr if ch_attr is not None else reply_target

    if ch is not None:
        raw_name = getattr(ch, "name", None)
        name_str = raw_name.strip() if isinstance(raw_name, str) else ""
        is_thread_like = isinstance(ch, discord.Thread) or name_str.startswith("🧵")
        if is_thread_like:
            parent = getattr(ch, "parent", None)
            parent_name = getattr(parent, "name", None) if parent is not None else None
            if isinstance(parent_name, str) and parent_name.strip():
                return parent_name.strip().lstrip("#").strip()
        if name_str:
            cleaned = name_str.lstrip("🧵").lstrip("#").strip()
            if cleaned:
                return cleaned

    if isinstance(fallback_name, str) and fallback_name.strip():
        return fallback_name.strip().lstrip("🧵").lstrip("#").strip()
    return ""


def pick_activity_verb(channel_name: str = "", rng: Any = None) -> str:
    """Pick a dynamic status verb blending channel-aware verbs with the general Zero verb pool."""
    global _last_picked_verb
    chooser = rng if rng is not None else random
    norm_ch = (channel_name or "").strip().lstrip("#").lower()
    ch_verbs = CHANNEL_ACTIVITY_VERBS.get(norm_ch)

    if ch_verbs:
        pool = list(ch_verbs) * 2 + [v for v in GENERAL_ACTIVITY_VERBS if v not in ch_verbs]
    else:
        pool = list(GENERAL_ACTIVITY_VERBS)

    filtered = [v for v in pool if v != _last_picked_verb] or pool
    picked = chooser.choice(filtered)
    _last_picked_verb = picked
    return picked


def format_active_presence_text(max_len: int = 128) -> Optional[str]:
    """Format the live Discord custom status string across all currently active channels."""
    if not channel_active_presence:
        return None

    ordered = sorted(
        channel_active_presence.values(),
        key=lambda item: float(item.get("started_at", 0.0)),
    )

    unique_channels: list[str] = []
    for entry in ordered:
        ch_name = str(entry.get("channel_name") or "").strip().lstrip("#")
        if ch_name and ch_name not in unique_channels:
            unique_channels.append(ch_name)

    latest = ordered[-1]
    single_verb = str(latest.get("verb") or "Crunching")
    multi_verb = str(
        latest.get("general_verb")
        or (single_verb if single_verb in GENERAL_ACTIVITY_VERBS else "Crunching")
    )

    if not unique_channels:
        return f"{single_verb} task..."[:max_len]

    if len(unique_channels) == 1:
        ch_verb = single_verb
        for entry in reversed(ordered):
            if str(entry.get("channel_name") or "").strip().lstrip("#") == unique_channels[0]:
                ch_verb = str(entry.get("verb") or single_verb)
                break
        return f"{ch_verb} in #{unique_channels[0]}..."[:max_len]

    if len(unique_channels) == 2:
        text = f"{multi_verb} in #{unique_channels[0]} & #{unique_channels[1]}..."
        return text[:max_len]

    if len(unique_channels) == 3:
        candidate = f"{multi_verb} in #{unique_channels[0]}, #{unique_channels[1]} & #{unique_channels[2]}..."
        if len(candidate) <= min(64, max_len):
            return candidate

    extra = len(unique_channels) - 2
    text = f"{multi_verb} in #{unique_channels[0]}, #{unique_channels[1]} +{extra} more..."
    if len(text) > max_len:
        text = f"{multi_verb} in #{unique_channels[0]} +{len(unique_channels) - 1} more..."
    return text[:max_len]


def register_active_presence(
    channel_id: int,
    channel_name: str = "",
    verb: Optional[str] = None,
    rng: Any = None,
) -> str:
    """Register an active turn for a channel and return the formatted multi-channel status text."""
    clean_name = (channel_name or "").strip().lstrip("#").strip()
    chosen_verb = verb or pick_activity_verb(clean_name, rng=rng)
    chooser = rng if rng is not None else random
    general_verb = (
        chosen_verb
        if chosen_verb in GENERAL_ACTIVITY_VERBS
        else chooser.choice(GENERAL_ACTIVITY_VERBS)
    )
    channel_active_presence[int(channel_id)] = {
        "channel_name": clean_name,
        "verb": chosen_verb,
        "general_verb": general_verb,
        "started_at": time.time(),
    }
    return format_active_presence_text() or f"{chosen_verb} task..."


def unregister_active_presence(channel_id: int, thread_id: Optional[int] = None) -> Optional[str]:
    """Unregister a finished turn's channel/thread and return the remaining active status text (or None)."""
    channel_active_presence.pop(int(channel_id), None)
    channel_active_reply_targets.pop(int(channel_id), None)
    if thread_id is not None:
        channel_active_presence.pop(int(thread_id), None)
        channel_active_reply_targets.pop(int(thread_id), None)
    return format_active_presence_text()



def _extract_bot_avatar_url(target: Any) -> Optional[str]:
    """Safely extract the bot's display avatar HTTP(S) URL from a Discord target."""
    if target is None:
        return None
    candidates = (
        getattr(getattr(target, "_state", None), "user", None),
        getattr(getattr(target, "guild", None), "me", None),
    )
    for user_obj in candidates:
        if user_obj is None:
            continue
        avatar = getattr(user_obj, "display_avatar", None)
        url = getattr(avatar, "url", None)
        if isinstance(url, str):
            cleaned = url.strip()
            if cleaned.startswith(("https://", "http://")):
                return cleaned
    return None


@dataclass
class TurnCoordinator:
    """Coordinates turn lifecycle state, timeouts, thread migration, and process watchdogs."""

    channel_id: int
    prompt: str
    mode: str
    reply_target: Any
    status_msg: Optional[discord.Message]
    conv_id: Optional[str]
    turn_start_time: float = 0.0
    baseline_step_index: int = -1
    last_activity_time: float = 0.0
    last_probe_time: float = 0.0
    last_reap_probe_time: float = 0.0
    last_beacon_touch: float = 0.0
    last_status_edit: float = 0.0
    escalated_to_thread: bool = False
    delivery_target: Any = None
    thread: Optional[discord.Thread] = None
    notify_root_channel: Any = None
    thread_jump_url: Optional[str] = None
    wedged_diagnostic: Optional[dict] = None
    timed_out: bool = False
    is_hard_ceiling: bool = False
    timeout_reason: Optional[str] = None
    last_agy_error: Optional[dict] = None
    result_received_at: Optional[float] = None
    agent_response_done_at: Optional[float] = None
    had_substantive_delta: bool = False
    current_action: str = "Processing..."
    recorded_usage: bool = False
    early_ack_sent: bool = False
    early_ack_msg: Optional[Any] = None
    disable_checklist: bool = False
    initial_checklist_message: Any = None

    def _is_forge_channel(self, rules: Optional[dict] = None) -> bool:
        """Return True if this coordinator targets #forge (where build cards track progress)."""
        active_rules = rules if isinstance(rules, dict) else (get_runtime_rules() or {})
        raw_forge_id = active_rules.get("forge_channel_id")
        if raw_forge_id is None:
            raw_forge_id = 1562899941595160657
        try:
            forge_cid = int(raw_forge_id)
        except (TypeError, ValueError):
            forge_cid = 1562899941595160657
        try:
            return int(self.channel_id) == forge_cid
        except (TypeError, ValueError):
            return False

    def __post_init__(self):
        now = self.turn_start_time if self.turn_start_time > 0 else time.time()
        if self.turn_start_time <= 0:
            self.turn_start_time = now
        if self.last_activity_time <= 0:
            self.last_activity_time = now
        if self.last_probe_time <= 0:
            self.last_probe_time = now
        if self.last_reap_probe_time <= 0:
            self.last_reap_probe_time = now
        if self.last_beacon_touch <= 0:
            self.last_beacon_touch = now
        if self.last_status_edit <= 0:
            self.last_status_edit = now

        if self.delivery_target is None:
            self.delivery_target = self.reply_target

        if self.prompt:
            channel_active_prompts[self.channel_id] = self.prompt
        if self.reply_target is not None:
            channel_active_reply_targets[self.channel_id] = self.reply_target
        self._heartbeat_tracker: Any = None
        self._last_heartbeat_poll: float = 0.0
        self._last_loop_check_ts: float = 0.0
        self._persisted_checklist_key: Optional[tuple[Any, str]] = None
        rules = get_runtime_rules() or {}
        is_forge_suppressed = self._is_forge_channel(rules)
        if is_forge_suppressed:
            checklist_enabled = False
        elif self.mode == "home":
            checklist_enabled = bool(rules.get("live_checklist_card_enabled", True))
        else:
            checklist_enabled = bool(rules.get("live_checklist_card_external_enabled", False))

        adopted_msg = self.initial_checklist_message
        adopted_steps = None
        if adopted_msg is None and not self.disable_checklist and not is_forge_suppressed:
            stashed = channel_steered_checklist_cards.pop(int(self.channel_id), None)
            if isinstance(stashed, dict):
                stashed_ts = float(stashed.get("ts") or 0.0)
                if (time.time() - stashed_ts) < 300.0:
                    adopted_msg = stashed.get("message")
                    adopted_steps = stashed.get("steps")

        self.checklist_controller: ChecklistCardController = ChecklistCardController(
            prompt=self.prompt,
            enabled=(checklist_enabled and not self.disable_checklist and not is_forge_suppressed),
            turn_start_time=self.turn_start_time,
            message=adopted_msg,
            inherited_steps=adopted_steps,
            avatar_url=_extract_bot_avatar_url(self.reply_target),
        )

    def refresh_activity_lease(self, proc_pid: Optional[int] = None) -> bool:
        """Poll 4-signal ground-truth heartbeats (child PIDs, SDK task logs, subagent transcripts).

        Renews last_activity_time if any background child or disk artifact is actively advancing.
        """
        now = time.time()
        if (now - self._last_heartbeat_poll) < 2.0:
            return False
        self._last_heartbeat_poll = now
        active = False

        if proc_pid:
            try:
                from tools.process_probe import get_process_children
                if len(get_process_children(proc_pid)) > 0:
                    active = True
            except Exception:
                pass

        if self.conv_id:
            try:
                if self._heartbeat_tracker is None:
                    from tools.forge import HeartbeatTracker
                    self._heartbeat_tracker = HeartbeatTracker(conv_id=str(self.conv_id))
                if self._heartbeat_tracker.poll_disk_progress(conv_id=str(self.conv_id)):
                    active = True
            except Exception:
                pass

        if active:
            self.touch_activity()
            self.maybe_touch_beacon()
        return active

    def touch_activity(self):
        """Record that stdout/stderr data or an event was received."""
        self.last_activity_time = time.time()

    def maybe_touch_beacon(self, state: str = "PROCESSING", interval: float = 10.0):
        """Update the bridge liveness beacon if enough time has elapsed."""
        now = time.time()
        if (now - self.last_beacon_touch) >= interval:
            update_beacon(state, self.prompt, channel_id=self.channel_id)
            self.last_beacon_touch = now

    async def sync_checklist_card(self, force: bool = False) -> bool:
        """Post or edit the live Components V2 checklist card and clear consumed status_msg."""
        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is None or not ctrl.enabled:
            return False

        updated = False
        if ctrl.should_render():
            target = self.delivery_target or self.reply_target
            if target is None:
                return False
            updated, consumed_status_msg = await ctrl.sync_card(
                target=target,
                status_msg=self.status_msg,
                current_action="",
                force=force,
            )
            if consumed_status_msg:
                self.status_msg = None

        if ctrl.message is not None:
            if self.status_msg is not None:
                if hasattr(self.status_msg, "delete") and callable(self.status_msg.delete):
                    try:
                        await self.status_msg.delete()
                    except Exception:
                        pass
                self.status_msg = None
            msg_id = getattr(ctrl.message, "id", None)
            if msg_id is not None:
                persist_key = (msg_id, ctrl.title)
                if persist_key != getattr(self, "_persisted_checklist_key", None):
                    try:
                        update_in_flight_checklist_msg(self.channel_id, msg_id, ctrl.title)
                        self._persisted_checklist_key = persist_key
                    except Exception:
                        pass
        return updated

    async def handoff_checklist_for_steering(
        self, note: str = "Updating plan with new instructions…"
    ) -> bool:
        """Pause active checklist card in-place and stash it for the steered turn to adopt."""
        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is None or not ctrl.enabled:
            return False
        msg, steps = await ctrl.prepare_for_steering(note=note)
        if msg is None:
            return False
        channel_steered_checklist_cards[int(self.channel_id)] = {
            "message": msg,
            "steps": steps,
            "title": ctrl.title,
            "ts": time.time(),
        }
        return True

    async def prepare_checklist_for_retry(self, reason: str = "Retrying…") -> Any:
        """Pause active checklist card in-place for a retry attempt and return the message to reuse."""
        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is None or not ctrl.enabled:
            return self.initial_checklist_message
        msg = await ctrl.prepare_for_retry(reason=reason)
        if msg is not None:
            return msg
        return self.initial_checklist_message

    async def finalize_checklist_card(
        self, failed: bool = False, timed_out: bool = False
    ) -> bool:
        """Finalize any active Components V2 checklist card so spinners never stay stranded."""
        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is None or not ctrl.enabled or (not ctrl.tracker.steps and ctrl.message is None):
            return False
        return await ctrl.finalize(failed=failed, timed_out=timed_out)

    async def update_status_ticker(
        self, ticker_enabled: Optional[bool] = None, force: bool = False
    ) -> bool:
        """Throttled status message edit with clean ANSI-stripped action text."""
        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is not None and ctrl.should_render():
            synced = await self.sync_checklist_card(force=force)
            if ctrl.message is not None:
                return synced
        now = time.time()
        if self.status_msg and (force or (now - self.last_status_edit >= 1.5)):
            if ticker_enabled is None:
                ticker_enabled = get_runtime_rules().get("live_status_ticker_enabled", False)
            if ticker_enabled:
                clean_action = re.sub(
                    r"\x1b(?:\[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])", "", self.current_action
                )
                try:
                    await self.status_msg.edit(content=f"⏳ *{clean_action}*")
                    self.last_status_edit = now
                    return True
                except Exception:
                    pass
        return False

    async def maybe_send_early_ack(
        self,
        stream_parser: Optional[AgyStreamParser] = None,
        timer: Optional[TurnTimer] = None,
        early_ack_enabled: bool = False,
        early_ack_seconds: float = 180.0,
    ) -> bool:
        """Deliver initial preliminary finding when early_ack_enabled is True.

        If disabled, discards any buffered deferred ack token from the stream parser immediately.
        When sent, updates self.early_ack_msg, self.delivery_target, and self.reply_target to the
        sent Discord Message so that subsequent responses thread cleanly onto the initial message.
        """
        if not early_ack_enabled:
            if stream_parser is not None:
                stream_parser.pop_deferred_ack()
            return False

        if not self.early_ack_sent:
            ack = stream_parser.pop_deferred_ack() if stream_parser else ""
            if ack and isinstance(ack, str) and ack.strip():
                text = format_for_discord(ack)
                if text:
                    target = self.delivery_target or self.reply_target
                    if target is not None:
                        try:
                            if hasattr(target, "reply"):
                                sent_m = await target.reply(text)
                            elif hasattr(target, "send"):
                                sent_m = await target.send(text)
                            else:
                                sent_m = None
                            self.early_ack_sent = True
                            if sent_m is not None:
                                self.early_ack_msg = sent_m
                                self.delivery_target = sent_m
                                self.reply_target = sent_m
                            return True
                        except Exception as e:
                            print(f"[TurnCoordinator] Failed sending early ack: {e}")
                            return False

        return False

    async def check_thread_escalation(
        self,
        proc: Any,
        escalation_enabled: bool,
        escalation_seconds: float,
    ) -> bool:
        """Check if turn execution time exceeded threshold and escalate root channel to a thread."""
        now = time.time()
        is_root_eligible = (
            self.mode == "home"
            and self.channel_id == TARGET_CHANNEL_ID
            and self.reply_target is not None
            and hasattr(self.reply_target, "create_thread")
            and not isinstance(getattr(self.reply_target, "channel", None), discord.Thread)
            and escalation_enabled
            and escalation_seconds > 0
            and not self.escalated_to_thread
        )

        if is_root_eligible and (now - self.turn_start_time) >= escalation_seconds:
            try:
                self.escalated_to_thread = True
                clean_title = generate_concise_thread_title(self.prompt)
                self.thread = await self.reply_target.create_thread(
                    name=f"🧵 {clean_title}", auto_archive_duration=1440
                )
                await self.reply_target.reply(
                    f"🧵 *Task execution exceeded {int(escalation_seconds)}s — migrating deliverable to {self.thread.mention}. `#zero-chat` remains free.*"
                )
                ctrl = getattr(self, "checklist_controller", None)
                if ctrl is not None and ctrl.message is not None:
                    note = (
                        f"Continued in {self.thread.mention}"
                        if getattr(self.thread, "mention", None)
                        else "Continued in thread"
                    )
                    await ctrl.detach_for_thread_migration(note=note)
                self.status_msg = None
                self.delivery_target = self.thread
                self.notify_root_channel = getattr(self.reply_target, "channel", None)
                self.thread_jump_url = self.thread.jump_url
                if proc:
                    channel_active_procs[self.thread.id] = proc
                    if TARGET_CHANNEL_ID in channel_active_procs:
                        del channel_active_procs[TARGET_CHANNEL_ID]
                if TARGET_CHANNEL_ID in channel_turn_phases:
                    channel_turn_phases[self.thread.id] = channel_turn_phases.pop(TARGET_CHANNEL_ID)
                if self.prompt:
                    channel_active_prompts[self.thread.id] = self.prompt
                    channel_active_prompts.pop(TARGET_CHANNEL_ID, None)
                if self.delivery_target is not None or self.reply_target is not None:
                    target_to_store = self.delivery_target if self.delivery_target is not None else self.reply_target
                    channel_active_reply_targets[self.thread.id] = target_to_store
                    channel_active_reply_targets.pop(TARGET_CHANNEL_ID, None)
                if TARGET_CHANNEL_ID in channel_active_presence:
                    channel_active_presence[self.thread.id] = channel_active_presence.pop(TARGET_CHANNEL_ID)
                return True
            except Exception as te:
                print(f"[BridgeEngine] Warning escalating turn to thread: {te}")
        return False

    def probe_process_wedge(self, proc_pid: Optional[int], output_snippet: str = "") -> bool:
        """Reap wedged leaf subprocesses after 12s silence and probe tree for interactive stdin deadlocks after 45s."""
        now = time.time()
        if not proc_pid:
            return False

        silence_duration = now - self.last_activity_time
        if silence_duration >= 12.0 and (now - self.last_reap_probe_time) >= 10.0:
            self.last_reap_probe_time = now
            try:
                reaped = reap_wedged_child_subprocesses(proc_pid, silence_duration)
                if reaped:
                    print(
                        f"[BridgeEngine] 🧹 Reaped {len(reaped)} wedged leaf subprocess(es) for PID {proc_pid} "
                        f"in channel {self.channel_id}: {'; '.join(reaped)}. Continuing turn..."
                    )
                    self.touch_activity()
                    return False
            except Exception as re_err:
                print(f"[BridgeEngine] Warning reaping wedged child subprocesses: {re_err}")

        if (now - self.last_activity_time) >= 45.0 and (now - self.last_probe_time) >= 10.0:
            self.last_probe_time = now
            try:
                diag = diagnose_process_tree(proc_pid, output_buffer=output_snippet)
                if diag.get("is_interactive_stdin"):
                    print(
                        f"[BridgeEngine] 🚨 Wedged interactive subprocess detected for PID {proc_pid} "
                        f"in channel {self.channel_id}: {diag.get('summary', 'interactive deadlock')}. Terminating early..."
                    )
                    self.wedged_diagnostic = diag
                    self.timed_out = True
                    return True
            except Exception as pe:
                print(f"[BridgeEngine] Warning running process probe: {pe}")
        return False

    def handle_wedge_detection(self, proc_pid: Optional[int], output_snippet: str = "") -> bool:
        """Alias for probe_process_wedge."""
        return self.probe_process_wedge(proc_pid, output_snippet=output_snippet)

    def check_watchdog_timeout(
        self,
        step_idle_timeout: float = 150.0,
        turn_timeout_seconds: float = 300.0,
        max_turn_ceiling: float = 0.0,
        has_active_children: bool = False,
        proc_pid: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Evaluate activity-renewed progress lease and runaway loop circuit breaker.

        The blind 30m wall-clock guillotine is retired (max_turn_ceiling defaults to 0.0).
        If max_turn_ceiling > 0 is explicitly supplied, it only triggers when the turn is also idle
        (no recent activity within step_idle_timeout and no active children/heartbeats).
        Returns: (is_timed_out, reason_description)
        """
        if proc_pid is not None or self.conv_id:
            if self.refresh_activity_lease(proc_pid=proc_pid):
                has_active_children = True

        now = time.time()
        idle_elapsed = now - self.last_activity_time
        is_step_idle = idle_elapsed >= step_idle_timeout and not has_active_children
        is_turn_timeout = idle_elapsed >= turn_timeout_seconds and not has_active_children

        # Runaway tool loop check (3 identical failing tool calls in a row), throttled to once per 5s
        last_loop_check = getattr(self, "_last_loop_check_ts", 0.0)
        if self.conv_id and (now - self.turn_start_time) >= 15.0 and (now - last_loop_check) >= 5.0:
            self._last_loop_check_ts = now
            try:
                from tools.forge import check_runaway_tool_loop
                is_loop, loop_reason = check_runaway_tool_loop(self.conv_id)
                if is_loop:
                    self.timed_out = True
                    self.timeout_reason = loop_reason
                    return True, loop_reason
            except Exception:
                pass

        # Retired wall-clock guillotine: never kill an actively progressing turn
        self.is_hard_ceiling = (
            max_turn_ceiling > 0.0
            and (now - self.turn_start_time) >= max_turn_ceiling
            and idle_elapsed >= step_idle_timeout
            and not has_active_children
        )

        if is_step_idle or is_turn_timeout or self.is_hard_ceiling:
            self.timed_out = True
            reason = (
                f"{int(max_turn_ceiling)}s hard ceiling"
                if self.is_hard_ceiling
                else (
                    f"{int(step_idle_timeout)}s step idle"
                    if is_step_idle
                    else f"{int(turn_timeout_seconds)}s turn idle"
                )
            )
            self.timeout_reason = reason
            return True, reason
        return False, ""

    def evaluate_completion_cutoffs(
        self,
        agent_done_window: float = 15.0,
    ) -> tuple[bool, str]:
        """Check if post-result, quiescent agent, or fast transcript completion cutoffs have been satisfied.

        Returns: (is_cutoff_reached, trigger_label)
        """
        now = time.time()
        silence_duration = now - self.last_activity_time
        has_completion_ts = (
            self.result_received_at is not None
            or self.agent_response_done_at is not None
        )
        can_fast_transcript_check = bool(
            self.conv_id and silence_duration >= 15.0
        )

        if not has_completion_ts and not can_fast_transcript_check:
            return False, ""

        # If there are active background tasks pending in this turn, or transcript turn is not yet complete, hold execution open
        t_status: dict[str, Any] = {}
        if self.conv_id:
            try:
                from tools.task_settle import get_turn_pending_tasks
                pending = get_turn_pending_tasks(self.conv_id)
                if pending:
                    return False, ""
                t_status = check_transcript_turn_status(
                    str(self.conv_id), min_step_index=self.baseline_step_index
                )
                if t_status.get("has_active_tool"):
                    if not (
                        t_status.get("reason") == "tool_output_pending"
                        and self.result_received_at is not None
                        and self.had_substantive_delta
                    ):
                        return False, ""
            except Exception:
                pass

        is_result_cutoff = (
            self.result_received_at is not None
            and (now - self.result_received_at) >= 1.5
        )
        is_agent_done_cutoff = (
            self.agent_response_done_at is not None
            and (now - self.agent_response_done_at) >= agent_done_window
            and silence_duration >= agent_done_window
        )
        if is_result_cutoff:
            return True, "Result event"
        if is_agent_done_cutoff:
            return True, f"Agent response DONE ({int(agent_done_window)}s quiescent)"

        fast_content = str(t_status.get("content") or "").strip()
        if (
            can_fast_transcript_check
            and t_status.get("is_complete")
            and fast_content
            and t_status.get("reason") != "no_reply"
            and not is_silence_sentinel(fast_content)
            and not is_internal_cli_leak(fast_content)
        ):
            return True, f"Fast transcript completion ({int(silence_duration)}s silence)"

        return False, ""

    def _active_phase_channel_id(self) -> int:
        if self.escalated_to_thread and self.thread and hasattr(self.thread, "id"):
            return int(self.thread.id)
        return int(self.channel_id)

    def process_stream_event(
        self,
        event: dict,
        stream_parser: Optional[AgyStreamParser] = None,
        timer: Optional[TurnTimer] = None,
    ) -> None:
        """Process a structured event from agy stream-json."""
        if not isinstance(event, dict):
            return

        ev_name = event.get("event") or event.get("type")
        ev_name_low = ev_name.lower() if isinstance(ev_name, str) else ev_name
        phase_cid = self._active_phase_channel_id()

        if stream_parser:
            stream_parser.process_event(event)

        ctrl = getattr(self, "checklist_controller", None)
        if ctrl is not None:
            ctrl.ingest_event(event)

        if ev_name_low == "init":
            new_cid = event.get("conversation_id")
            if new_cid:
                self.conv_id = new_cid
                set_channel_session_id(self.channel_id, self.mode, new_cid)

        elif ev_name_low == "step_update":
            # Any new step update means the turn is actively continuing; clear any prior intermediate result timestamp
            self.result_received_at = None
            step = event.get("step_update", {})
            if not isinstance(step, dict):
                step = {}
            stype_raw = step.get("step_type")
            stype = stype_raw.lower() if isinstance(stype_raw, str) else stype_raw
            sstate = step.get("state")
            sstate_up = sstate.upper() if isinstance(sstate, str) else sstate
            tname = step.get("tool_name") or (step.get("tool_info") or {}).get("name")

            if stype in ("system_message", "system"):
                self.agent_response_done_at = None
                self.result_received_at = None
                set_channel_turn_phase(phase_cid, "tool_loop", tool_name=tname)
                if timer:
                    timer.mark_event(tool_name=tname)
                if tname:
                    self.current_action = f"Calling tool: {tname}..."
            elif (stype == "tool" or tname) and sstate_up != "DONE":
                set_channel_turn_phase(phase_cid, "tool_loop", tool_name=tname)
                if timer:
                    timer.mark_event(tool_name=tname)
                self.agent_response_done_at = None
                tinfo = step.get("tool_info", {})
                params = tinfo.get("parameters", {})
                if tname == "run_command" and "CommandLine" in params:
                    self.current_action = format_command_preview(params["CommandLine"])
                elif tname == "view_file" and "AbsolutePath" in params:
                    fpath = Path(params["AbsolutePath"]).name
                    self.current_action = f"Reading: {fpath}..."
                elif tname == "grep_search" and "Query" in params:
                    self.current_action = f"Searching: {params['Query'][:50]}..."
                elif tname == "replace_file_content" and "TargetFile" in params:
                    fpath = Path(params["TargetFile"]).name
                    self.current_action = f"Editing: {fpath}..."
                elif tname == "call_mcp_tool":
                    mcp_tool = params.get("ToolName", "mcp")
                    self.current_action = f"Querying {mcp_tool}..."
                elif isinstance(tname, str) and (
                    tname == "update_steps" or tname.endswith(":update_steps")
                ):
                    self.current_action = "Updating task checklist..."
                else:
                    self.current_action = f"Calling tool: {tname}..."

            elif stype == "agent_response":
                delta = step.get("text_delta") or step.get("text") or step.get("content")
                if delta and isinstance(delta, str) and delta.strip():
                    if not is_internal_cli_leak(delta):
                        self.had_substantive_delta = True
                        set_channel_turn_phase(phase_cid, "streaming_text")
                        if timer:
                            timer.mark_event(is_token=True)
                        self.current_action = "Drafting response..."
                if sstate_up == "DONE" and self.had_substantive_delta:
                    is_pending = (
                        getattr(stream_parser, "has_pending_background_task", False)
                        is True
                    )
                    if not is_pending and self.conv_id:
                        try:
                            from tools.task_settle import get_turn_pending_tasks
                            is_pending = bool(get_turn_pending_tasks(self.conv_id))
                        except Exception:
                            pass
                    if not is_pending and self.agent_response_done_at is None:
                        self.agent_response_done_at = time.time()

        elif ev_name_low in ("system_message", "system"):
            self.agent_response_done_at = None
            self.result_received_at = None
            set_channel_turn_phase(phase_cid, "tool_loop")
            if timer:
                timer.mark_event()

        elif ev_name_low == "result" or "result" in event:
            res_data = event.get("result", {}) if isinstance(event.get("result"), dict) else event
            res_cid = res_data.get("conversation_id")
            if res_cid:
                if self.escalated_to_thread and self.thread and hasattr(self.thread, "id"):
                    set_channel_session_id(self.thread.id, self.mode, res_cid)
                    clear_channel_session_id(TARGET_CHANNEL_ID, "home")
                else:
                    set_channel_session_id(self.channel_id, self.mode, res_cid)
                self.conv_id = res_cid

            # Do not arm result_received_at if background tasks are still pending
            is_intermediate = (
                getattr(stream_parser, "has_pending_background_task", False) is True
            )
            if not is_intermediate and self.conv_id:
                try:
                    from tools.task_settle import get_turn_pending_tasks
                    if get_turn_pending_tasks(str(self.conv_id)):
                        is_intermediate = True
                except Exception:
                    pass
            if not is_intermediate:
                if timer:
                    timer.mark_result()
                if self.result_received_at is None:
                    self.result_received_at = time.time()
                self.current_action = "Finalizing output..."
                set_channel_turn_phase(self._active_phase_channel_id(), "finalizing")

            if not self.recorded_usage:
                usage = res_data.get("usage") or event.get("usage")
                if usage:
                    try:
                        from tools.bridge_telemetry import record_token_usage

                        record_token_usage(
                            channel_id=self.channel_id,
                            usage=usage,
                            conv_id=self.conv_id or res_cid,
                            mode=self.mode,
                            reply_target=self.delivery_target or self.reply_target,
                            thread=self.thread,
                            escalated_to_thread=self.escalated_to_thread,
                        )
                        self.recorded_usage = True
                    except Exception as te:
                        print(f"[TurnCoordinator] Failed recording token telemetry: {te}")

    def handle_line(
        self,
        line_s: str,
        stream_parser: Optional[AgyStreamParser] = None,
        timer: Optional[TurnTimer] = None,
    ) -> Optional[dict]:
        """Parse a single output line (JSON stream-json event or formatted terminal text)."""
        line_s = line_s.strip()
        if not line_s:
            return None

        if line_s.startswith("{") and line_s.endswith("}"):
            try:
                ev = json.loads(line_s)
                self.process_stream_event(ev, stream_parser=stream_parser, timer=timer)
                return ev
            except Exception:
                return None

        if line_s.startswith("● "):
            self.current_action = line_s[:100]
        elif "(Calls tool:" in line_s:
            self.current_action = line_s[:100]
        elif "AGY_ERROR:" in line_s:
            agy_err = parse_agy_error(line_s)
            if agy_err:
                self.last_agy_error = agy_err
        return None

    async def execute_stream_loop(
        self,
        proc: Any,
        stdout_reader: asyncio.StreamReader,
        stream_parser: AgyStreamParser,
        timer: TurnTimer,
        rules: Optional[dict] = None,
        worker_name: str = "worker",
        on_recycle: Optional[Callable[..., Any]] = None,
        get_last_agy_error: Optional[Callable[[], Optional[dict]]] = None,
    ) -> str:
        """Execute stream reading loop for a persistent worker daemon."""
        if rules is None:
            rules = get_runtime_rules()
            if self.checklist_controller is not None and (
                self.disable_checklist or self._is_forge_channel(rules)
            ):
                self.checklist_controller.set_enabled(False)
        elif self.checklist_controller is not None:
            if self.disable_checklist or self._is_forge_channel(rules):
                self.checklist_controller.set_enabled(False)
            elif self.mode == "home" and "live_checklist_card_enabled" in rules:
                self.checklist_controller.set_enabled(bool(rules["live_checklist_card_enabled"]))
            elif self.mode != "home" and "live_checklist_card_external_enabled" in rules:
                self.checklist_controller.set_enabled(
                    bool(rules["live_checklist_card_external_enabled"])
                )

        watchdog_timeout = float(rules.get("turn_watchdog_seconds", 300.0))
        max_turn_ceiling = float(rules.get("turn_max_ceiling_seconds", 0.0))
        escalation_seconds = float(rules.get("auto_thread_escalation_seconds", 180.0))
        escalation_enabled = rules.get("auto_thread_escalation_enabled", True)
        ticker_enabled = rules.get("live_status_ticker_enabled", False)

        output_response = ""
        while True:
            # 1. Thread escalation check (#zero-chat root only)
            await self.check_thread_escalation(
                proc=proc,
                escalation_enabled=escalation_enabled,
                escalation_seconds=escalation_seconds,
            )

            # 2. Read next line with timeout
            line_bytes = None
            while line_bytes is None:
                try:
                    line_bytes = await asyncio.wait_for(
                        stdout_reader.readline(), timeout=5.0
                    )
                    self.touch_activity()
                except asyncio.TimeoutError:
                    proc_pid = getattr(proc, "pid", None) if proc else None

                    # Early ack check (e.g. check-in after early_ack_seconds during long tool execution)
                    await self.maybe_send_early_ack(
                        stream_parser=stream_parser,
                        timer=timer,
                        early_ack_enabled=bool(rules.get("early_ack_enabled", False)),
                        early_ack_seconds=float(rules.get("early_ack_seconds", 180.0)),
                    )

                    # Check for wedged interactive subprocess at >= 45s of silence
                    if await asyncio.to_thread(self.probe_process_wedge, proc_pid):
                        if on_recycle:
                            await on_recycle()
                        return self.format_diagnostic_beacon(proc_pid=proc_pid)

                    has_children = False
                    if proc_pid:
                        try:
                            from tools.process_probe import get_process_children
                            has_children = len(await asyncio.to_thread(get_process_children, proc_pid)) > 0
                            if has_children:
                                self.maybe_touch_beacon()
                        except Exception:
                            pass

                    # Watchdog timeout check
                    is_timeout, reason = await asyncio.to_thread(
                        self.check_watchdog_timeout,
                        step_idle_timeout=watchdog_timeout,
                        turn_timeout_seconds=watchdog_timeout,
                        max_turn_ceiling=max_turn_ceiling,
                        has_active_children=has_children,
                        proc_pid=proc_pid,
                    )
                    if is_timeout:
                        print(
                            f"[BridgeEngine] ⚠️ Watchdog timeout: #{worker_name} worker exceeded {reason}. Recycling..."
                        )
                        if on_recycle:
                            await on_recycle()
                        raise TimeoutError(
                            f"Turn watchdog timeout ({reason}) exceeded in #{worker_name}"
                        )

            if self.wedged_diagnostic is not None:
                break

            # 3. Handle EOF / premature termination
            if not line_bytes:
                await asyncio.sleep(0.05)
                # Check for intentional mid-turn steering cancellation
                is_steered = (self.channel_id in steering_channels) or (
                    bool(self.thread and getattr(self.thread, "id", None) in steering_channels)
                )
                if is_steered:
                    proc_pid = getattr(proc, "pid", None) if proc else None
                    print(
                        f"[BridgeEngine] 🧭 Mid-turn steering: active worker for #{worker_name} "
                        f"(PID {proc_pid}) was cancelled for revised directive."
                    )
                    if on_recycle:
                        try:
                            await on_recycle(keep_conv_id=True)
                        except TypeError:
                            await on_recycle()
                    return ""

                last_err = self.last_agy_error or (
                    get_last_agy_error() if get_last_agy_error else None
                )
                if last_err and not self.last_agy_error:
                    self.last_agy_error = last_err
                proc_rc = getattr(proc, "returncode", None) if proc else None
                proc_pid = getattr(proc, "pid", None) if proc else None

                err_detail = ""
                if last_err:
                    err_detail = f": {last_err}"
                elif proc_rc is not None:
                    err_detail = f" (exit code {proc_rc})"

                print(f"[BridgeEngine] ⚠️ Persistent worker for #{worker_name} exited unexpectedly{err_detail}.")
                if on_recycle:
                    await on_recycle()
                if last_err:
                    return format_agy_error_message(
                        last_err,
                        elapsed_sec=int(time.time() - self.turn_start_time),
                        pid_str=f"PID {proc_pid}" if proc_pid else "",
                    )
                raise RuntimeError(
                    f"Persistent worker for #{worker_name} terminated unexpectedly{err_detail}"
                )

            # 4. Handle substantive line
            line_s = line_bytes.decode("utf-8", errors="replace").strip()
            if not line_s:
                continue

            ev = self.handle_line(line_s, stream_parser=stream_parser, timer=timer)
            await self.sync_checklist_card()
            await self.maybe_send_early_ack(
                stream_parser=stream_parser,
                timer=timer,
                early_ack_enabled=bool(rules.get("early_ack_enabled", False)),
                early_ack_seconds=float(rules.get("early_ack_seconds", 180.0)),
            )
            if ev and (ev.get("event") == "result" or "result" in ev):
                now_res = time.time()
                res_data = ev.get("result", {}) if isinstance(ev.get("result"), dict) else ev
                res_resp = str(res_data.get("response") or "")
                if (
                    (now_res - self.turn_start_time) < 1.5
                    and not self.had_substantive_delta
                    and (not res_resp or is_internal_cli_leak(res_resp))
                ):
                    print(
                        f"[BridgeEngine] ⚠️ Stale 'result' event received in #{worker_name} after only "
                        f"{now_res - self.turn_start_time:.3f}s with no turn delta. Discarding residue..."
                    )
                    self.result_received_at = None
                    if get_channel_turn_phase(self._active_phase_channel_id()) == "finalizing":
                        set_channel_turn_phase(self._active_phase_channel_id(), "tool_loop")
                    continue

                res_cid = res_data.get("conversation_id")
                active_cid = res_cid or self.conv_id
                last_err_now = self.last_agy_error or (
                    get_last_agy_error() if get_last_agy_error else None
                )
                has_terminal_error = bool(last_err_now or res_data.get("error"))
                has_pending_bg = (
                    getattr(stream_parser, "has_pending_background_task", False)
                    is True
                )
                if (active_cid or has_pending_bg) and not has_terminal_error:
                    try:
                        pending_sdk_tasks = []
                        t_status = {}
                        if active_cid:
                            from tools.task_settle import get_turn_pending_tasks
                            pending_sdk_tasks = get_turn_pending_tasks(str(active_cid))
                            t_status = check_transcript_turn_status(
                                str(active_cid), min_step_index=self.baseline_step_index
                            )
                        candidate_resp = (
                            stream_parser.get_final_response(fallback_result=res_resp)
                            or res_resp
                        ).strip()
                        has_substantive_resp = bool(
                            candidate_resp
                            and not is_internal_cli_leak(candidate_resp)
                            and not any(
                                phrase in candidate_resp.lower()
                                for phrase in (
                                    "no tools were called",
                                    "summary of accomplishments will be delivered",
                                    "will wait for it to finish",
                                    "i have launched the command",
                                    "completing silently",
                                    "executing silently",
                                )
                            )
                        )
                        has_result_done = (
                            res_data.get("status") in ("DONE", "SUCCESS")
                            or bool(res_resp.strip())
                        )
                        is_unflushed_tool_output_race = (
                            not has_pending_bg
                            and len(pending_sdk_tasks) == 0
                            and t_status.get("reason") == "tool_output_pending"
                            and has_result_done
                            and has_substantive_resp
                        )
                        if (
                            has_pending_bg
                            or pending_sdk_tasks
                            or (
                                t_status.get("has_active_tool")
                                and not is_unflushed_tool_output_race
                            )
                        ):
                            print(
                                f"[BridgeEngine] ⏳ Intermediate result received in #{worker_name} while background task/tool active "
                                f"(tasks={len(pending_sdk_tasks)}, stream_bg={has_pending_bg}, reason={t_status.get('reason')}); continuing stdout stream..."
                            )
                            self.result_received_at = None
                            if get_channel_turn_phase(self._active_phase_channel_id()) == "finalizing":
                                set_channel_turn_phase(self._active_phase_channel_id(), "tool_loop")
                            stream_parser.reset_pre_completion_draft()
                            continue
                    except Exception as pte:
                        print(f"[BridgeEngine] Warning checking pending tasks on result: {pte}")

                output_response = stream_parser.get_final_response(
                    fallback_result=res_data.get("response", "")
                )
                err_check = (stream_parser.error_response or output_response or "").strip()
                if not output_response and getattr(stream_parser, "interrupted_since_last_step", False):
                    err_check = "Error: The stream was interrupted (EOF)"
                if err_check.startswith("Error:") and any(
                    t_marker in err_check
                    for t_marker in (
                        "TLS handshake timeout",
                        "oauth2.googleapis.com/token",
                        "i/o timeout",
                        "connection reset by peer",
                        "EOF",
                        "server_error",
                        "temporarily unavailable",
                        "INVALID_ARGUMENT",
                        "invalid argument",
                        "code 400",
                        "NOT_FOUND",
                        "not found",
                        "code 404",
                    )
                ):
                    print(
                        f"[BridgeEngine] 🔄 Transient upstream OAuth/TLS error in #{worker_name}: "
                        f"{err_check[:140]}. Recycling worker for retry..."
                    )
                    if on_recycle:
                        try:
                            await on_recycle(keep_conv_id=True)
                        except TypeError:
                            await on_recycle()
                    raise RuntimeError(f"Transient upstream API error in #{worker_name}: {err_check[:160]}")
                if res_cid:
                    if self.escalated_to_thread and self.thread and hasattr(self.thread, "id"):
                        set_channel_session_id(self.thread.id, self.mode, res_cid)
                        clear_channel_session_id(TARGET_CHANNEL_ID, "home")
                        if on_recycle:
                            await on_recycle(new_conv_id=None)
                        print(
                            f"[BridgeEngine] 🧵 Bound session {res_cid} to migrated thread {self.thread.id} and recycled root worker."
                        )
                    else:
                        self.conv_id = res_cid
                        set_channel_session_id(self.channel_id, self.mode, res_cid)
                break

            # 5. Live status ticker update
            await self.update_status_ticker(ticker_enabled=ticker_enabled)

            # 6. Early ack check
            await self.maybe_send_early_ack(
                stream_parser=stream_parser,
                timer=timer,
                early_ack_enabled=bool(rules.get("early_ack_enabled", False)),
                early_ack_seconds=float(rules.get("early_ack_seconds", 180.0)),
            )

            # 7. Beacon update
            self.maybe_touch_beacon()

        return output_response

    def harvest_fallback(
        self,
        output_response: str,
        active_cid: Optional[str] = None,
        proc: Any = None,
        turn_timeout_seconds: float = 300.0,
    ) -> tuple[str, bool]:
        """Audit response for empty, leak, or silence sentinels, harvest from transcript,
        and apply authoritative error beacons if necessary.

        Returns: (final_text, was_harvested)
        """
        cid = active_cid or self.conv_id
        if self.escalated_to_thread and self.thread and hasattr(self.thread, "id"):
            cid = cid or getattr(self.thread, "id", None)

        final_text = output_response or ""
        cls = classify_outbound_response(final_text, mode=self.mode)
        is_silence = is_silence_sentinel(final_text) or cls.kind == "silent"
        is_empty_or_placeholder = (
            not final_text
            or final_text.startswith("*(")
            or len(final_text.strip()) == 0
            or (self.timed_out and _is_stale_wait_narration(final_text))
        )
        is_leak = cls.kind == "leak"

        proc_rc = getattr(proc, "returncode", None) if proc else None
        is_post_result_sigterm = (
            (
                self.result_received_at is not None
                or self.agent_response_done_at is not None
                or is_silence
            )
            and proc_rc in (-15, 143, 255, -9, 137)
            and not self.timed_out
            and not self.wedged_diagnostic
            and not self.last_agy_error
        )

        has_process_failure = (
            self.timed_out
            or self.wedged_diagnostic
            or self.last_agy_error
            or (proc_rc not in (0, None) and not is_post_result_sigterm)
        )

        is_home_turf = is_home_channel(self.channel_id)
        is_autonomous_system_turn = (
            self.prompt.lstrip().startswith("[SYSTEM NOTIFICATION:")
            or (self.status_msg is None and not hasattr(self.reply_target, "reply"))
        )

        # Attempt transcript harvest first if output is empty or was interrupted
        was_harvested = False
        if (
            is_empty_or_placeholder
            or is_leak
            or (is_home_turf and self.mode == "home" and is_silence and not is_autonomous_system_turn)
        ):
            harvested = harvest_transcript_response(
                str(cid) if cid else None,
                min_step_index=self.baseline_step_index,
            )
            if (
                harvested
                and not is_internal_cli_leak(harvested)
                and not _is_stale_wait_narration(harvested)
            ):
                print(
                    f"[BridgeEngine] 🌾 Harvested response from on-disk transcript for session {cid} "
                    f"({len(harvested)} chars)."
                )
                final_text = f"⚠️ *(Recovered from session transcript following process cutoff)*\n\n{harvested}"
                is_empty_or_placeholder = False
                is_leak = False
                is_silence = False
                was_harvested = True

        # In excluded channels (e.g. #baseball owned exclusively by Ivy), NEVER emit diagnostic error beacons or leaks,
        # but ALWAYS deliver substantive responses if the model produced an answer (even if returncode was non-zero on exit)
        if is_excluded_channel(self.channel_id):
            if is_empty_or_placeholder or is_leak or is_silence:
                return "[NO_REPLY]", False

        # Genuine non-error silence without output maps to [NO_REPLY] in non-home channels, external mode,
        # or autonomous system notifications (e.g. deduplicated detached task synthesis turns).
        if (
            (not is_home_turf or self.mode == "external" or (is_autonomous_system_turn and is_silence))
            and (is_leak or is_silence)
            and not has_process_failure
        ):
            final_text = "[NO_REPLY]"
            return final_text, False

        should_emit_beacon = (
            (is_home_turf and self.mode == "home" and (is_empty_or_placeholder or is_leak or is_silence))
            or ((not is_home_turf or self.mode == "external") and has_process_failure and (is_empty_or_placeholder or is_leak or is_silence))
        )

        if should_emit_beacon:
            proc_pid = getattr(proc, "pid", None) if proc else None
            returncode = getattr(proc, "returncode", None) if proc else None
            if self.timed_out and not self.wedged_diagnostic and not self.last_agy_error:
                final_text = self.format_timeout_checkpoint_receipt(
                    proc_pid=proc_pid,
                    turn_timeout_seconds=turn_timeout_seconds,
                )
            else:
                final_text = self.format_diagnostic_beacon(
                    proc_pid=proc_pid,
                    returncode=returncode,
                    turn_timeout_seconds=turn_timeout_seconds,
                )

        return final_text, was_harvested

    def teardown(self, proc: Any = None, br_module: Any = None):
        """Teardown active turn state and process registrations."""
        self.cleanup_process(proc=proc, br_module=br_module)

    def cleanup_process(self, proc: Any = None, br_module: Any = None):
        """Clean up active process mapping, in-flight state, and restore beacon to IDLE if all workers are idle."""
        if self.channel_id in channel_active_procs:
            del channel_active_procs[self.channel_id]
        channel_active_prompts.pop(self.channel_id, None)
        channel_active_reply_targets.pop(self.channel_id, None)
        clear_channel_turn_phase(self.channel_id)
        try:
            purge_channel_steers(self.channel_id)
        except Exception:
            pass
        thread_id = (
            getattr(self.thread, "id", None)
            if (self.escalated_to_thread and self.thread and hasattr(self.thread, "id"))
            else None
        )
        if thread_id is not None:
            if thread_id in channel_active_procs:
                del channel_active_procs[thread_id]
            channel_active_prompts.pop(thread_id, None)
            channel_active_reply_targets.pop(thread_id, None)
            clear_channel_turn_phase(thread_id)
            try:
                purge_channel_steers(thread_id)
            except Exception:
                pass
        unregister_active_presence(self.channel_id, thread_id=thread_id)

        if self.mode == "home":
            if br_module and hasattr(br_module, "active_proc"):
                br_module.active_proc = None
            try:
                clear_in_flight(self.channel_id)
            except Exception:
                pass
        else:
            if br_module and hasattr(br_module, "ext_active_proc"):
                br_module.ext_active_proc = None

        if not any(p and getattr(p, "returncode", None) is None for p in channel_active_procs.values()):
            update_beacon("IDLE", "")

    def format_timeout_checkpoint_receipt(
        self,
        proc_pid: Optional[int] = None,
        turn_timeout_seconds: float = 300.0,
    ) -> str:
        """Format a clear checkpoint receipt when a timed-out turn yields no substantive reply."""
        elapsed_s = max(0, int(time.time() - self.turn_start_time))
        elapsed_tag = f" ({elapsed_s}s elapsed)" if elapsed_s > 0 else ""
        pid_tag = f" [PID {proc_pid}]" if proc_pid else ""
        if self.is_hard_ceiling:
            return (
                f"⚠️ **Turn Reached Execution Ceiling{elapsed_tag}:**{pid_tag} "
                "State is preserved on disk — reply to resume from checkpoint."
            )
        reason_detail = (
            f" ({self.timeout_reason})"
            if self.timeout_reason
            else f" ({int(turn_timeout_seconds)}s limit)"
        )
        return (
            f"⚠️ **Turn Timed Out{reason_detail}{elapsed_tag}:**{pid_tag} "
            "No substantive reply was produced before cutoff. "
            "Session state is preserved on disk — reply to resume from checkpoint."
        )

    def format_diagnostic_beacon(
        self,
        proc_pid: Optional[int] = None,
        returncode: Optional[int] = None,
        turn_timeout_seconds: float = 300.0,
    ) -> str:
        """Format an authoritative diagnostic report when a turn fails or drops output."""
        elapsed_sec = int(time.time() - self.turn_start_time)
        pid_str = f"PID {proc_pid}" if proc_pid else "unknown PID"

        if self.wedged_diagnostic:
            culprit = self.wedged_diagnostic.get("culprit") or {}
            c_name = culprit.get("name") or culprit.get("cmdline") or pid_str
            c_wchan = culprit.get("wchan") or "unknown"
            c_pid = culprit.get("pid") or (proc_pid if proc_pid else "?")
            return (
                f"⚠️ **Subprocess Wedged on Interactive Input:**\n\n"
                f"{self.wedged_diagnostic['summary']}\n\n"
                f"• **Culprit:** `{c_name}` (PID {c_pid})\n"
                f"• **Kernel Wait Channel:** `{c_wchan}`\n"
                f"• **Diagnostic:** A tool spawned an interactive command without automated flags. "
                f"The subprocess was terminated after {elapsed_sec}s of silence to prevent an indefinite hang."
            )
        if self.timed_out:
            if self.is_hard_ceiling:
                return (
                    f"⚠️ **Turn Timed Out (Hard Ceiling):** Turn exceeded hard ceiling limit "
                    f"({pid_str}). Terminated to prevent unbounded execution."
                )
            if self.timeout_reason and "step idle" in self.timeout_reason:
                return (
                    f"⚠️ **Turn Timed Out (Step Inactivity):** Subprocess produced zero output for {self.timeout_reason} "
                    f"({pid_str}). No complete response was produced."
                )
            return (
                f"⚠️ **Turn Timed Out:** Subprocess exceeded watchdog limit of {int(turn_timeout_seconds)}s "
                f"({pid_str}). No complete response was produced."
            )
        if self.last_agy_error or returncode == 3:
            err_dict = self.last_agy_error or {}
            if err_dict:
                return format_agy_error_message(err_dict, elapsed_sec=elapsed_sec, pid_str=pid_str)
            return (
                f"⚠️ **Model API Failure (CLI Exit Code 3):** Process terminated with exit code 3 after "
                f"{elapsed_sec}s ({pid_str}). Upstream model request failed."
            )
        if returncode not in (0, None):
            return (
                f"⚠️ **Turn Failed:** Process terminated with exit code {returncode} after {elapsed_sec}s "
                f"({pid_str}). No complete output was produced."
            )
        return (
            f"⚠️ **Turn Incomplete:** Agent process exited after {elapsed_sec}s ({pid_str}) without "
            f"generating output or a recoverable transcript."
        )
