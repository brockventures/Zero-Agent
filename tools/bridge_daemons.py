# ruff: noqa
"""
Zero Discord Bridge - Persistent Channel Worker Daemons Module
Manages warm, 24/7 persistent agy CLI instances in stream-json mode for dedicated
high-velocity channels (#zero-chat, #the-banana-stand, #lounge).
Eliminates the ~4.5s cold start down to ~150ms first-token latency while preserving
channel context isolation and air-gap boundaries.
"""

import asyncio
import json
import os
import re
import time
from collections import deque
from typing import Any
import discord

from tools.bridge_state import (
    TARGET_CHANNEL_ID,
    FORGE_CHANNEL_ID,
    BASEBALL_CHANNEL_ID,
    get_active_agent_role,
    get_extra_agy_dirs,
    get_primary_channel_id,
    is_ivy_agent,
    is_vulcan_agent,
    get_runtime_rules,
    get_channel_session_id,
    set_channel_session_id,
    clear_channel_session_id,
    increment_session_turn,
    reset_session_meta,
    check_compaction_needed,
    get_active_model,
    get_channel_runtime_model,
    update_beacon,
    record_in_flight,
    consume_pending_choice_button_turn,
    record_daemon_pids,
)
from tools.bridge_formatting import (
    AgyStreamParser,
    parse_agy_error,
)
from tools.bridge_engine import (
    TurnCoordinator,
    channel_active_procs,
    channel_active_prompts,
    clear_channel_turn_phase,
    resolve_channel_label,
    register_active_presence,
    set_channel_turn_phase,
)
from tools.bridge_steering import purge_channel_steers
from tools.process_probe import get_process_children
from tools.task_settle import get_turn_pending_tasks

PRINT_TIMEOUT = os.getenv("AGY_PRINT_TIMEOUT", "4h")
IDLE_WORKER_TIMEOUT_SECONDS = float(os.getenv("AGY_IDLE_WORKER_TIMEOUT", "1200"))

_INTERIM_WAITING_PHRASES = (
    "will wait for it to finish",
    "launched the command",
    "running as a background task",
    "background task in progress",
    "waiting for the background task",
    "waiting for background task",
    "completing silently",
    "executing silently",
    "waiting silently",
    "stand by",
    "standing by",
    "hold on",
    "hang tight",
    "one moment",
    "just a sec",
    "working on it",
)

_INTERIM_LAUNCH_RE = re.compile(
    r"^(?:i(?:'m| am)\s+)?(?:running|checking|starting|launching|executing|fetching|"
    r"querying|polling|probing|investigating|diagnosing|scanning|pulling|building|"
    r"testing|waiting)\b",
    re.IGNORECASE,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONVERSATION_NOT_FOUND_RE = re.compile(
    r"""\bconversation\s+(?:(["'`])([^"'`\s]+)\1|([A-Za-z0-9][A-Za-z0-9._:-]*))\s+not\s+found\b""",
    re.IGNORECASE,
)


def is_conversation_not_found_error(text: str | None) -> bool:
    """Return True if AGY output/stderr reports a missing conversation ID."""
    if not text:
        return False
    cleaned = _ANSI_ESCAPE_RE.sub("", text) if "\x1b" in text else text
    return bool(_CONVERSATION_NOT_FOUND_RE.search(cleaned))


def _is_interim_waiting_chatter(text: str | None) -> bool:
    """Return True if text is empty, placeholder, or short interim waiting/launch narration."""
    from tools.task_settle import is_substantive_response

    if not is_substantive_response(text):
        return True
    stripped = (text or "").strip()
    if len(stripped) > 220 or "\n" in stripped or "```" in stripped:
        return False
    low = stripped.lower()
    if any(phrase in low for phrase in _INTERIM_WAITING_PHRASES):
        return True
    if len(stripped) <= 140 and _INTERIM_LAUNCH_RE.match(stripped):
        return True
    return False

BANANA_STAND_CHANNEL_ID = 1534436119888793750
LOUNGE_CHANNEL_ID = 1534452820995080192
ZERO_OPS_CHANNEL_ID = 1544953279664889888


def _resolve_print_timeout() -> str:
    """Resolve AGY print timeout dynamically from env, falling back to module default."""
    raw = os.getenv("AGY_PRINT_TIMEOUT")
    if raw is not None and raw.strip():
        return raw.strip()
    return PRINT_TIMEOUT


def _build_agy_worker_cmd(conv_id: str | None = None, active_model: str | None = None) -> list[str]:
    """Build persistent agy CLI argument list with role extra --add-dir mounts and dynamic timeout."""
    cmd = [
        "agy",
        "--add-dir=/workspace",
    ]
    seen_dirs = {"/workspace"}
    for extra_dir in get_extra_agy_dirs():
        if extra_dir not in seen_dirs:
            seen_dirs.add(extra_dir)
            cmd.append(f"--add-dir={extra_dir}")
    cmd.extend([
        "--input-format=stream-json",
        "--output-format=stream-json",
        "--dangerously-skip-permissions",
        f"--print-timeout={_resolve_print_timeout()}",
        "--print=",
    ])
    if conv_id:
        cmd.append(f"--conversation={conv_id}")
    if active_model:
        cmd.append(f"--model={active_model}")
    return cmd


def build_dedicated_channel_configs(target_channel_id: int | None = None) -> dict[int, dict[str, Any]]:
    """Build role-scoped dedicated persistent channel configurations for Zero, Vulcan, or Ivy."""
    role = get_active_agent_role()
    primary_cid = get_primary_channel_id() if target_channel_id is None else int(target_channel_id)

    is_zero_role = role == "zero"
    primary_name = "forge" if role == "vulcan" else ("baseball" if role == "ivy" else "zero-chat")
    primary_sess_key = (
        str(FORGE_CHANNEL_ID)
        if role == "vulcan"
        else (str(BASEBALL_CHANNEL_ID) if role == "ivy" else "home")
    )
    return {
        primary_cid: {
            "name": primary_name,
            "mode": "home",
            "sess_key": primary_sess_key,
            "always_warm": True,
        },
        ZERO_OPS_CHANNEL_ID: {
            "name": "zero-ops",
            "mode": "home",
            "sess_key": str(ZERO_OPS_CHANNEL_ID),
            "always_warm": is_zero_role,
        },
        LOUNGE_CHANNEL_ID: {
            "name": "lounge",
            "mode": "external",
            "sess_key": str(LOUNGE_CHANNEL_ID),
            "always_warm": is_zero_role,
        },
    }


DEDICATED_CHANNEL_CONFIGS = build_dedicated_channel_configs()


def is_dedicated_channel(channel_id: int | str) -> bool:
    """Check if channel ID belongs to the dedicated 24/7 persistent daemons."""
    try:
        cid = int(channel_id)
    except (ValueError, TypeError):
        return False
    return cid in DEDICATED_CHANNEL_CONFIGS


def is_persistent_daemons_enabled() -> bool:
    """Check runtime rules to see if persistent worker daemons are enabled."""
    rules = get_runtime_rules()
    return bool(rules.get("persistent_daemons_enabled", True))


def _fire_presence(apply_presence_fn, *args, **kwargs):
    """Fire-and-forget Discord presence updates without blocking the turn path."""
    if not apply_presence_fn:
        return
    res = None
    try:
        res = apply_presence_fn(*args, **kwargs)
        if asyncio.iscoroutine(res):
            async def _safe_presence():
                try:
                    await res
                except Exception:
                    pass

            asyncio.create_task(_safe_presence())
    except Exception:
        if asyncio.iscoroutine(res):
            res.close()

from tools.bridge_pipeline import (
    TurnTimer,
    prepare_turn_prompt,
    deliver_turn_output,
)

class PersistentChannelWorker:
    """A dedicated, 24/7 warm agy CLI instance bound to a specific Discord channel."""

    def __init__(
        self,
        channel_id: int,
        name: str,
        mode: str,
        sess_key: str,
        always_warm: bool | None = None,
    ):
        self.channel_id = channel_id
        self.name = name
        self.mode = mode
        self.sess_key = sess_key
        self.always_warm: bool = (
            (channel_id == TARGET_CHANNEL_ID) if always_warm is None else bool(always_warm)
        )
        self.proc: asyncio.subprocess.Process | None = None
        self.conv_id: str | None = None
        self.is_ready: bool = False
        self.lock = asyncio.Lock()
        self.start_lock = asyncio.Lock()
        self.stderr_task: asyncio.Task | None = None
        self.recent_stderr: deque[str] = deque(maxlen=50)
        self.last_agy_error: dict | None = None
        self.started_at: float = 0.0
        self.turn_count: int = 0
        self.last_turn_at: float = 0.0
        self.pending_carryforward: str | None = None
        self.pending_eng_carryforward: str | None = None
        self._last_session_turns: int = 0
        self._post_turn_compaction_task: asyncio.Task | None = None
        self._last_crashed_conv_id: str | None = None
        self._conv_crash_count: int = 0

    async def _drain_stderr(self):
        """Continuously drain stderr so pipe buffer never deadlocks the Go process,
        and capture structured AGY_ERROR payloads for instant triage.
        """
        try:
            while self.proc and self.proc.stderr:
                line_bytes = await self.proc.stderr.readline()
                if not line_bytes:
                    break
                line_s = line_bytes.decode("utf-8", errors="replace").strip()
                if line_s:
                    self.recent_stderr.append(line_s)
                    if "AGY_ERROR:" in line_s:
                        err_payload = parse_agy_error(line_s)
                        if err_payload:
                            self.last_agy_error = err_payload
                            print(f"[BridgeDaemon] 🚨 Captured AGY_ERROR in #{self.name}: {err_payload}")
        except (asyncio.CancelledError, Exception):
            pass

    async def start(self):
        """Boot the persistent worker, retrying once on the fallback model if the CLI rejects the configured one."""
        from tools.bridge_models import (
            ModelSelectionError,
            format_fallback_notice,
            get_fallback_model,
            list_available_models,
        )
        self._forced_model = None
        try:
            await self._start_inner()
        except ModelSelectionError as me:
            available = await asyncio.to_thread(list_available_models, True)
            if not available or me.model in available:
                print(f"[BridgeDaemon] 🔄 Transient CLI model-list rejection for {me.model} on #{self.name}; retrying once before fallback...")
                await asyncio.sleep(2.0)
                try:
                    await self._start_inner()
                    return
                except ModelSelectionError:
                    pass
            fallback = get_fallback_model(available, exclude=me.model) if available else None
            if not fallback:
                raise
            print(f"[BridgeDaemon] ⚠️ CLI rejected model {me.model} for #{self.name}; retrying on fallback {fallback}.")
            self._forced_model = fallback
            self.fallback_info = format_fallback_notice(me.model, fallback, reason="was rejected by the CLI")
            await self._start_inner()

    async def _start_inner(self, _retried_missing_conv: bool = False):
        """Boot the persistent agy CLI instance in stream-json mode and register init."""
        async with self.start_lock:
            if self.is_ready and self.proc is not None and self.proc.returncode is None:
                return

            force_fresh_conv = bool(_retried_missing_conv)
            for attempt in range(2):
                self.is_ready = False
                if force_fresh_conv:
                    self.conv_id = None
                elif not self.conv_id:
                    self.conv_id = get_channel_session_id(self.channel_id, self.mode)
                attempted_conv_id = self.conv_id

                from tools.bridge_models import get_channel_model_override
                active_model = (
                    getattr(self, "_forced_model", None)
                    or get_channel_runtime_model(self.channel_id)
                    or get_channel_model_override(self.channel_id, self.name)
                    or get_active_model()
                )
                cmd = _build_agy_worker_cmd(conv_id=self.conv_id, active_model=active_model)

                print(f"[BridgeDaemon] Spawning persistent worker for #{self.name} (conv={self.conv_id or 'new'}, model={active_model})...")
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd="/workspace",
                    env={**os.environ, "DISCORD_CHANNEL_ID": str(self.channel_id)},
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=16 * 1024 * 1024,
                )
                self.started_at = time.time()

                init_line_text = ""
                try:
                    init_line = await asyncio.wait_for(proc.stdout.readline(), timeout=35.0)
                    if not init_line:
                        raise RuntimeError(f"Worker for #{self.name} exited before emitting init")
                    init_line_text = init_line.decode("utf-8", errors="replace").strip()
                    init_data = json.loads(init_line_text)
                    if init_data.get("event") == "error" or init_data.get("type") == "error":
                        raise RuntimeError(f"Worker for #{self.name} emitted error during init: {init_line_text}")
                    cid = init_data.get("conversation_id")
                    if cid:
                        self.conv_id = cid
                        set_channel_session_id(self.channel_id, self.mode, cid)
                    self.proc = proc
                    self.is_ready = True
                    self.recent_stderr.clear()
                    print(f"[BridgeDaemon] 🟢 Warm worker ready for #{self.name} (PID: {self.proc.pid}, Conv: {self.conv_id})")
                    try:
                        record_daemon_pids([w.proc.pid for w in daemon_manager.workers.values() if w.proc and w.proc.pid])
                    except Exception:
                        pass
                    break
                except Exception as e:
                    print(f"[BridgeDaemon] ❌ Failed to initialize worker for #{self.name}: {e}")
                    stderr_text = ""
                    try:
                        if proc.stderr:
                            stderr_text = (await asyncio.wait_for(proc.stderr.read(4096), timeout=2.0)).decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    self.proc = None
                    self.is_ready = False

                    combined_err = f"{stderr_text}\n{init_line_text}\n{e}"
                    if (
                        not force_fresh_conv
                        and attempt == 0
                        and attempted_conv_id
                        and is_conversation_not_found_error(combined_err)
                    ):
                        print(
                            f"[BridgeDaemon] 🧹 Missing/expired conversation ID '{attempted_conv_id}' for #{self.name}; "
                            "clearing session and retrying fresh without --conversation."
                        )
                        self.conv_id = None
                        self._conv_crash_count = 0
                        self._last_crashed_conv_id = None
                        self.recent_stderr.clear()
                        clear_channel_session_id(self.channel_id, self.mode)
                        force_fresh_conv = True
                        continue

                    from tools.bridge_models import ModelSelectionError, is_model_error
                    if active_model and not getattr(self, "_forced_model", None) and is_model_error(combined_err):
                        raise ModelSelectionError(active_model, stderr_text.strip()[:300]) from e
                    raise

            self.stderr_task = asyncio.create_task(self._drain_stderr())

    async def shutdown(self):
        """Gracefully terminate worker process."""
        self.is_ready = False
        if (
            self._post_turn_compaction_task is not None
            and not self._post_turn_compaction_task.done()
            and self._post_turn_compaction_task is not asyncio.current_task()
        ):
            self._post_turn_compaction_task.cancel()
            self._post_turn_compaction_task = None
        if self.stderr_task and not self.stderr_task.done():
            self.stderr_task.cancel()
            self.stderr_task = None

        if self.proc:
            try:
                self.proc.terminate()
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                except (asyncio.TimeoutError, Exception):
                    self.proc.kill()
            except Exception:
                pass
            self.proc = None
            print(f"[BridgeDaemon] Worker #{self.name} terminated.")

    def is_idle_reapable(
        self,
        now: float | None = None,
        idle_timeout: float | None = None,
    ) -> bool:
        """Check if this worker is eligible for idle reaping."""
        if self.always_warm or self.channel_id == TARGET_CHANNEL_ID:
            return False
        if not self.is_ready or self.proc is None or self.proc.returncode is not None:
            return False
        if self.lock.locked() or self.start_lock.locked():
            return False
        if self.channel_id in channel_active_procs:
            return False
        now_ts = time.time() if now is None else now
        timeout = IDLE_WORKER_TIMEOUT_SECONDS if idle_timeout is None else idle_timeout
        last_activity = max(self.started_at, self.last_turn_at)
        if (now_ts - last_activity) < timeout:
            return False
        if get_process_children(self.proc.pid):
            return False
        if self.conv_id and get_turn_pending_tasks(self.conv_id):
            return False
        return True

    async def reap_if_idle(
        self,
        now: float | None = None,
        idle_timeout: float | None = None,
    ) -> bool:
        """Shut down this worker if it has been idle past timeout and has no active children/tasks."""
        if not self.is_idle_reapable(now=now, idle_timeout=idle_timeout):
            return False
        saved_conv_id = self.conv_id
        await self.shutdown()
        self.conv_id = saved_conv_id
        try:
            record_daemon_pids([
                w.proc.pid
                for w in daemon_manager.workers.values()
                if w.proc and w.proc.pid and w.proc.returncode is None
            ])
        except Exception:
            pass
        print(f"[BridgeDaemon] 💤 Reaped idle worker #{self.name} (preserved conv={self.conv_id}).")
        return True

    async def recycle(self, new_conv_id: str | None = None, keep_conv_id: bool = False):
        """Recycle worker process with an optional new conversation ID (e.g. post-compaction)."""
        await self.shutdown()
        if new_conv_id:
            self.conv_id = new_conv_id
            set_channel_session_id(self.channel_id, self.mode, new_conv_id)
        elif keep_conv_id:
            # Preserve current session conversation ID across process recycle (e.g. mid-turn steering)
            pass
        else:
            self.conv_id = None
            clear_channel_session_id(self.channel_id, self.mode)
        await self.start()

    def _has_active_sdk_tasks(self) -> bool:
        """Check whether this worker has active child processes or unsettled SDK background tasks."""
        try:
            if self.proc and self.proc.pid and get_process_children(self.proc.pid):
                return True
        except Exception:
            pass
        try:
            if self.conv_id and get_turn_pending_tasks(self.conv_id):
                return True
        except Exception:
            pass
        return False

    def _check_high_water_compaction(self, current_turns: int) -> tuple[bool, str]:
        """Check emergency 1.5x high-water compaction threshold (graceful fallback for 2-arg test stubs)."""
        try:
            should_compact, reason = check_compaction_needed(
                self.conv_id, current_turns, high_water_multiplier=1.5
            )
            return bool(should_compact), reason or ""
        except TypeError:
            return False, ""

    def _schedule_post_turn_compaction(self):
        """Schedule background post-turn idle compaction check if none is currently active."""
        if self._post_turn_compaction_task is not None and not self._post_turn_compaction_task.done():
            return
        try:
            self._post_turn_compaction_task = asyncio.create_task(self._maybe_compact_post_turn())
        except RuntimeError:
            pass

    async def _maybe_compact_post_turn(self) -> bool:
        """Run session compaction, warm worker recycle, and summary generation during post-turn idle window."""
        from tools.bridge_runner import reset_session_keys

        try:
            async with self.lock:
                if self._has_active_sdk_tasks():
                    print(
                        f"[BridgeDaemon] ⏳ Deferring post-turn compaction for #{self.name}: "
                        f"active SDK background tasks or child processes present."
                    )
                    return False

                should_compact, compact_reason = check_compaction_needed(
                    self.conv_id, self._last_session_turns
                )
                in_reset_keys = self.sess_key in reset_session_keys
                if not should_compact and not in_reset_keys:
                    return False

                reset_session_keys.discard(self.sess_key)
                old_conv_id = self.conv_id
                reset_session_meta(self.sess_key)
                self.turn_count = 0
                self._last_session_turns = 0
                await self.recycle(new_conv_id=None)

                if old_conv_id:
                    if self.mode == "home":
                        try:
                            from tools.session_summarizer import (
                                generate_summary,
                                get_carryforward_context,
                            )
                            await asyncio.to_thread(
                                generate_summary, conv_id=old_conv_id, sess_key=self.sess_key
                            )
                            carry_ctx = await asyncio.to_thread(
                                get_carryforward_context, sess_key=self.sess_key
                            )
                            if carry_ctx:
                                self.pending_carryforward = carry_ctx
                            print(
                                f"[BridgeDaemon] 🔄 Post-turn compacted & pre-warmed home worker #{self.name} "
                                f"({compact_reason or 'manual reset'})."
                            )
                        except Exception as e:
                            print(f"[BridgeDaemon] Error generating post-turn home carry-forward context: {e}")
                    else:
                        try:
                            from tools.session_summarizer import (
                                generate_summary,
                                get_engineering_carryforward_context,
                            )
                            await asyncio.to_thread(
                                generate_summary, conv_id=old_conv_id, sess_key=self.sess_key
                            )
                            eng_ctx = await asyncio.to_thread(
                                get_engineering_carryforward_context, sess_key=self.sess_key
                            )
                            if eng_ctx:
                                self.pending_eng_carryforward = eng_ctx
                            print(
                                f"[BridgeDaemon] 🔄 Post-turn compacted & pre-warmed external worker #{self.name} "
                                f"({compact_reason or 'manual reset'})."
                            )
                        except Exception as ce:
                            print(f"[BridgeDaemon] Error generating post-turn external carry-forward context: {ce}")
                return True
        except asyncio.CancelledError:
            raise
        except Exception as err:
            print(f"[BridgeDaemon] ⚠️ Error in post-turn compaction for #{self.name}: {err}")
            return False
        finally:
            if self._post_turn_compaction_task is asyncio.current_task():
                self._post_turn_compaction_task = None

    async def execute_turn(
        self,
        prompt: str,
        status_msg: discord.Message | None,
        reply_target: discord.Message | discord.TextChannel | discord.Thread,
        attachments: list[str],
        mode: str | None = None,
        channel_id: int | None = None,
        author_name: str = "",
        apply_presence_fn=None,
        button_choice_fn=None,
        quick_choice_view_cls=None,
        reload_fn=None,
        is_last_word: bool = False,
        last_word_bot_id: str | None = None,
        last_word_bot_name: str | None = None,
        last_word_streak: int = 0,
        queued_at: float | None = None,
        is_settle_reinvocation: bool = False,
        is_physical_mention: bool = False,
        pre_settle_text: str | None = None,
        is_ambient_chime_in: bool = False,
        from_choice_button: bool = False,
        deliver_output: bool = True,
        **kwargs,
    ):
        """Execute a conversational turn on the persistent warm worker via stdin/stdout streaming."""
        if is_settle_reinvocation:
            return await self._execute_turn_core(
                prompt=prompt,
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=attachments,
                author_name=author_name,
                apply_presence_fn=apply_presence_fn,
                button_choice_fn=button_choice_fn,
                quick_choice_view_cls=quick_choice_view_cls,
                reload_fn=reload_fn,
                is_last_word=is_last_word,
                last_word_bot_id=last_word_bot_id,
                last_word_bot_name=last_word_bot_name,
                last_word_streak=last_word_streak,
                queued_at=queued_at,
                is_settle_reinvocation=True,
                is_physical_mention=is_physical_mention,
                pre_settle_text=pre_settle_text,
                is_ambient_chime_in=is_ambient_chime_in,
                from_choice_button=from_choice_button,
                deliver_output=deliver_output,
            )

        async with self.lock:
            result = await self._execute_turn_core(
                prompt=prompt,
                status_msg=status_msg,
                reply_target=reply_target,
                attachments=attachments,
                author_name=author_name,
                apply_presence_fn=apply_presence_fn,
                button_choice_fn=button_choice_fn,
                quick_choice_view_cls=quick_choice_view_cls,
                reload_fn=reload_fn,
                is_last_word=is_last_word,
                last_word_bot_id=last_word_bot_id,
                last_word_bot_name=last_word_bot_name,
                last_word_streak=last_word_streak,
                queued_at=queued_at,
                is_settle_reinvocation=False,
                is_physical_mention=is_physical_mention,
                pre_settle_text=pre_settle_text,
                is_ambient_chime_in=is_ambient_chime_in,
                from_choice_button=from_choice_button,
                deliver_output=deliver_output,
            )
        self._schedule_post_turn_compaction()
        return result

    async def _execute_turn_core(
        self,
        prompt: str,
        status_msg: discord.Message | None,
        reply_target: discord.Message | discord.TextChannel | discord.Thread,
        attachments: list[str],
        author_name: str = "",
        apply_presence_fn=None,
        button_choice_fn=None,
        quick_choice_view_cls=None,
        reload_fn=None,
        is_last_word: bool = False,
        last_word_bot_id: str | None = None,
        last_word_bot_name: str | None = None,
        last_word_streak: int = 0,
        queued_at: float | None = None,
        is_settle_reinvocation: bool = False,
        is_physical_mention: bool = False,
        pre_settle_text: str | None = None,
        is_ambient_chime_in: bool = False,
        from_choice_button: bool = False,
        deliver_output: bool = True,
    ):
        from tools.bridge_runner import (
            steering_channels,
            reset_session_keys,
        )
        import tools.bridge_runner as br

        timer = TurnTimer(
            channel_id=self.channel_id,
            channel_name=self.name,
            queued_at=queued_at,
        )

        eng_carry_block = ""
        if not is_settle_reinvocation:
            # 1. Compaction / Reset Check & Pending Post-Turn Carry-Forward Consumption
            timer.mark_compaction_start()
            if self.mode == "home" and self.pending_carryforward:
                carry_ctx = self.pending_carryforward
                self.pending_carryforward = None
                prompt = f"[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n{carry_ctx}\n\n[CURRENT USER PROMPT]: {prompt}"
                print(f"[BridgeDaemon] 📥 Injected stashed post-turn carry-forward context for #{self.name}.")
            elif self.mode != "home" and self.pending_eng_carryforward:
                eng_ctx = self.pending_eng_carryforward
                self.pending_eng_carryforward = None
                eng_carry_block = f"\n[PREVIOUS SESSION ENGINEERING DELTA]:\n{eng_ctx}\n\n"
                print(f"[BridgeDaemon] 📥 Injected stashed post-turn engineering carry-forward delta for #{self.name}.")

            current_turns = increment_session_turn(self.sess_key)
            self._last_session_turns = current_turns
            should_compact, compact_reason = self._check_high_water_compaction(current_turns)

            if should_compact or (self.sess_key in reset_session_keys):
                reset_session_keys.discard(self.sess_key)
                old_conv_id = self.conv_id
                reset_session_meta(self.sess_key)
                self.turn_count = 0
                self._last_session_turns = 0
                await self.recycle(new_conv_id=None)

                if old_conv_id:
                    if self.mode == "home":
                        try:
                            from tools.session_summarizer import generate_summary, get_carryforward_context
                            await asyncio.to_thread(generate_summary, conv_id=old_conv_id, sess_key=self.sess_key)
                            carry_ctx = await asyncio.to_thread(get_carryforward_context, sess_key=self.sess_key)
                            if carry_ctx:
                                prompt = f"[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n{carry_ctx}\n\n[CURRENT USER PROMPT]: {prompt}"
                                print(f"[BridgeDaemon] 🔄 Auto-compacted home worker #{self.name} ({compact_reason or 'manual reset'}).")
                        except Exception as e:
                            print(f"[BridgeDaemon] Error generating home carry-forward context: {e}")
                    else:
                        try:
                            from tools.session_summarizer import generate_summary, get_engineering_carryforward_context
                            await asyncio.to_thread(generate_summary, conv_id=old_conv_id, sess_key=self.sess_key)
                            eng_ctx = await asyncio.to_thread(get_engineering_carryforward_context, sess_key=self.sess_key)
                            if eng_ctx:
                                eng_carry_block = f"\n[PREVIOUS SESSION ENGINEERING DELTA]:\n{eng_ctx}\n\n"
                        except Exception as ce:
                            print(f"[BridgeDaemon] Error generating external carry-forward context: {ce}")
            timer.mark_compaction_end()

            # Ingest any pending carry-forward summaries from overnight rollover if not already injected
            if "[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:" not in prompt and not eng_carry_block:
                if self.mode == "home":
                    try:
                        from tools.session_summarizer import get_carryforward_context
                        carry_ctx = await asyncio.to_thread(get_carryforward_context, sess_key=self.sess_key)
                        if carry_ctx:
                            prompt = f"[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n{carry_ctx}\n\n[CURRENT USER PROMPT]: {prompt}"
                            print(f"[BridgeDaemon] 📥 Injected pending carry-forward context for #{self.name} from overnight rollover.")
                    except Exception as e:
                        print(f"[BridgeDaemon] Error checking pending carry-forward context: {e}")
                else:
                    try:
                        from tools.session_summarizer import get_engineering_carryforward_context
                        eng_ctx = await asyncio.to_thread(get_engineering_carryforward_context, sess_key=self.sess_key)
                        if eng_ctx:
                            eng_carry_block = f"\n[PREVIOUS SESSION ENGINEERING DELTA]:\n{eng_ctx}\n\n"
                            print(f"[BridgeDaemon] 📥 Injected pending engineering carry-forward delta for #{self.name} from overnight rollover.")
                    except Exception as ce:
                        print(f"[BridgeDaemon] Error checking pending engineering carry-forward context: {ce}")

        # 2. Ensure worker is running & responsive
        timer.mark_boot_start()
        if not self.is_ready or self.proc is None or self.proc.returncode is not None:
            await self.start()

        # Notify the channel on every turn that runs on a fallback model
        fb_notice = getattr(self, "fallback_info", None)
        if fb_notice and reply_target:
            try:
                await getattr(reply_target, "channel", reply_target).send(fb_notice)
            except Exception as ne:
                print(f"[BridgeDaemon] Warning delivering model fallback notice: {ne}")

        # Non-blocking pre-turn drain of any stray residual bytes in stdout StreamReader buffer
        if self.proc and self.proc.stdout:
            try:
                buf = getattr(self.proc.stdout, "_buffer", None)
                if buf and isinstance(buf, (bytearray, list)):
                    discarded_len = len(buf)
                    buf.clear()
                    if discarded_len > 0:
                        print(f"[BridgeDaemon] 🧹 Drained {discarded_len} residual bytes from #{self.name} stdout buffer.")
            except Exception as de:
                print(f"[BridgeDaemon] Warning draining residual stdout buffer: {de}")
        timer.mark_boot_end()

        # 3. Format Prompt
        timer.mark_ctx_start()
        if (
            reply_target
            and getattr(reply_target, "reference", None)
            and not getattr(reply_target.reference, "resolved", None)
        ):
            try:
                ref_id = reply_target.reference.message_id
                if ref_id and hasattr(reply_target, "channel") and hasattr(reply_target.channel, "fetch_message"):
                    reply_target.reference.resolved = await reply_target.channel.fetch_message(ref_id)
            except Exception as fe:
                print(f"[BridgeDaemon] Warning pre-resolving message reference {ref_id}: {fe}")

        prepared_prompt = await asyncio.to_thread(
            prepare_turn_prompt,
            prompt=prompt,
            mode=self.mode,
            channel_id=self.channel_id,
            sess_key=self.sess_key,
            author_name=author_name,
            reply_target=reply_target,
            eng_carry_block=eng_carry_block,
        )
        timer.mark_ctx_end()

        # 4. Set global process hooks for mid-turn steering and presence
        effective_from_choice = bool(
            from_choice_button
            or getattr(reply_target, "from_choice_button", False)
            or (
                self.mode == "home"
                and isinstance(getattr(reply_target, "content", None), str)
                and getattr(reply_target, "content", "").startswith("🔘 **Selected:**")
            )
            or (self.mode == "home" and consume_pending_choice_button_turn(self.channel_id, prompt))
        )
        channel_active_procs[self.channel_id] = self.proc
        channel_active_prompts[self.channel_id] = prompt
        update_beacon("PROCESSING", prompt, channel_id=self.channel_id)
        record_in_flight(
            channel_id=self.channel_id,
            prompt=prompt,
            conv_id=self.conv_id,
            status_msg_id=status_msg.id if status_msg else None,
            pid=self.proc.pid if self.proc else None,
            from_choice_button=effective_from_choice,
        )
        if self.mode == "home" and self.channel_id in (TARGET_CHANNEL_ID, get_primary_channel_id()):
            br.active_proc = self.proc
        elif self.mode != "home":
            br.ext_active_proc = self.proc

        ch_title = resolve_channel_label(reply_target, fallback_name=self.name)
        turn_text = register_active_presence(self.channel_id, ch_title)

        self.last_agy_error = None
        rules = get_runtime_rules()
        turn_start_time = time.time()
        from tools.bridge_stream import get_latest_transcript_step_index
        baseline_step_index = get_latest_transcript_step_index(self.conv_id)

        coord = TurnCoordinator(
            channel_id=self.channel_id,
            prompt=prompt,
            mode=self.mode,
            reply_target=reply_target,
            status_msg=status_msg,
            conv_id=self.conv_id,
            turn_start_time=turn_start_time,
            baseline_step_index=baseline_step_index,
            disable_checklist=bool(is_settle_reinvocation),
        )

        purge_channel_steers(self.channel_id)
        clear_channel_turn_phase(self.channel_id)
        set_channel_turn_phase(self.channel_id, "starting")

        try:
            # 5. Send NDJSON user message on stdin immediately before Discord presence update
            payload = {"event": "user", "message": {"content": prepared_prompt}}
            timer.mark_send()
            self.proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()

            _fire_presence(apply_presence_fn, custom_activity=turn_text, status_override="dnd")

            # 6. Stream events from stdout via TurnCoordinator
            stream_parser = AgyStreamParser(conv_id=self.conv_id)
            output_response = await coord.execute_stream_loop(
                proc=self.proc,
                stdout_reader=self.proc.stdout,
                stream_parser=stream_parser,
                timer=timer,
                rules=rules,
                worker_name=self.name,
                on_recycle=self.recycle,
                get_last_agy_error=lambda: self.last_agy_error,
            )
        except Exception as te:
            if self.channel_id in steering_channels:
                steering_channels.discard(self.channel_id)
                try:
                    await coord.handoff_checklist_for_steering()
                except Exception:
                    pass
                timer.finish("STEERED")
                print(
                    f"[BridgeDaemon] 🧭 Mid-turn steering in #{self.name}: cancelled active turn ({te}). "
                    f"Purging worker state for incoming directive."
                )
                try:
                    await self.recycle(keep_conv_id=True)
                except Exception as rec_err:
                    print(f"[BridgeDaemon] Error recycling worker after steering: {rec_err}")
                return
            try:
                await coord.finalize_checklist_card(
                    failed=True,
                    timed_out=bool(coord.timed_out),
                )
            except Exception:
                pass
            timer.finish(f"FAILED: {te}")
            stderr_snapshot = "\n".join(self.recent_stderr)
            if is_conversation_not_found_error(f"{stderr_snapshot}\n{te}"):
                print(
                    f"[BridgeDaemon] 🧹 Turn execution failed in #{self.name} with missing conversation ID "
                    f"({self.conv_id}); clearing session and recycling fresh..."
                )
                self.conv_id = None
                self._conv_crash_count = 0
                self._last_crashed_conv_id = None
                self.recent_stderr.clear()
                clear_channel_session_id(self.channel_id, self.mode)
            else:
                print(f"[BridgeDaemon] ⚠️ Turn execution failed in #{self.name}: {te}. Recycling worker to purge pipe state...")
            try:
                await self.recycle()
            except Exception as rec_err:
                print(f"[BridgeDaemon] Error recycling worker after failure: {rec_err}")
            raise
        finally:
            try:
                from tools.bridge_handlers import record_unconsumed_steers_on_turn_exit
                record_unconsumed_steers_on_turn_exit(self.channel_id)
            except Exception:
                pass
            coord.cleanup_process(proc=self.proc, br_module=br)
            clear_channel_turn_phase(self.channel_id)
            try:
                purge_channel_steers(self.channel_id)
            except Exception:
                pass
            _fire_presence(apply_presence_fn)

        # Clean attachments
        for fpath in attachments:
            try:
                os.unlink(fpath)
            except Exception:
                pass

        # Steering check
        if self.channel_id in steering_channels:
            steering_channels.discard(self.channel_id)
            try:
                await coord.handoff_checklist_for_steering()
            except Exception:
                pass
            timer.finish("STEERED")
            print(f"[BridgeDaemon] 🧭 Mid-turn steering executed in #{self.name}. Discarding stale turn response.")
            try:
                await self.recycle(keep_conv_id=True)
            except Exception as rec_err:
                print(f"[BridgeDaemon] Error recycling worker after steering: {rec_err}")
            return

        # Fallback to on-disk transcript if output was empty or placeholder and not explicit silence
        output_response, _ = coord.harvest_fallback(
            output_response=output_response,
            proc=self.proc,
            turn_timeout_seconds=float(rules.get("turn_watchdog_seconds", 300.0)),
        )

        if not is_settle_reinvocation:
            self.turn_count += 1
        self.last_turn_at = time.time()
        self._conv_crash_count = 0
        self._last_crashed_conv_id = None
        if coord.conv_id:
            self.conv_id = coord.conv_id

        final_text = output_response or "*(No output from agent)*"

        if not is_settle_reinvocation and self.conv_id:
            import tools.task_settle as task_settle

            pending_fn = (
                get_turn_pending_tasks
                if getattr(get_turn_pending_tasks, "__module__", "") != "tools.task_settle"
                else task_settle.get_turn_pending_tasks
            )
            try:
                pending_before = await asyncio.to_thread(pending_fn, self.conv_id)
            except Exception as pbe:
                print(f"[BridgeDaemon] Warning checking pending tasks before settle: {pbe}")
                pending_before = []

            has_pending_before = bool(
                pending_before
                or getattr(stream_parser, "has_pending_background_task", False)
            )
            if has_pending_before:
                async def _reinvoke_for_settle(
                    prompt: str,
                    status_msg: Any,
                    reply_target: Any,
                    attachments: list[str],
                    mode: str | None = None,
                    channel_id: int | None = None,
                    is_settle_reinvocation: bool = True,
                    pre_settle_text: str | None = None,
                    **reinvoke_kwargs,
                ):
                    return await self._execute_turn_core(
                        prompt=prompt,
                        status_msg=status_msg,
                        reply_target=reply_target,
                        attachments=attachments,
                        author_name=reinvoke_kwargs.get("author_name", author_name),
                        apply_presence_fn=reinvoke_kwargs.get("apply_presence_fn", apply_presence_fn),
                        button_choice_fn=reinvoke_kwargs.get("button_choice_fn", button_choice_fn),
                        quick_choice_view_cls=reinvoke_kwargs.get("quick_choice_view_cls", quick_choice_view_cls),
                        reload_fn=reinvoke_kwargs.get("reload_fn", reload_fn),
                        is_last_word=reinvoke_kwargs.get("is_last_word", is_last_word),
                        last_word_bot_id=reinvoke_kwargs.get("last_word_bot_id", last_word_bot_id),
                        last_word_bot_name=reinvoke_kwargs.get("last_word_bot_name", last_word_bot_name),
                        last_word_streak=reinvoke_kwargs.get("last_word_streak", last_word_streak),
                        is_settle_reinvocation=True,
                        is_physical_mention=reinvoke_kwargs.get("is_physical_mention", is_physical_mention),
                        pre_settle_text=pre_settle_text,
                        is_ambient_chime_in=reinvoke_kwargs.get("is_ambient_chime_in", is_ambient_chime_in),
                        from_choice_button=reinvoke_kwargs.get("from_choice_button", from_choice_button),
                        deliver_output=False,
                    )

                settle_current_text = "" if _is_interim_waiting_chatter(final_text) else final_text
                was_settled, settled_text = await task_settle.evaluate_and_settle_turn(
                    conv_id=self.conv_id,
                    channel_id=self.channel_id,
                    mode=self.mode,
                    status_msg=coord.status_msg,
                    reply_target=reply_target,
                    reinvoke_coro_fn=_reinvoke_for_settle,
                    current_text=settle_current_text,
                )
                if was_settled:
                    if settled_text:
                        final_text = settled_text
                else:
                    try:
                        still_pending_after = await asyncio.to_thread(pending_fn, self.conv_id)
                    except Exception:
                        still_pending_after = []
                    if still_pending_after and _is_interim_waiting_chatter(final_text):
                        print(
                            f"[BridgeDaemon] 🤫 Suppressing interim waiting chatter in #{self.name} "
                            f"while {len(still_pending_after)} pending background task(s) await async outbox wakeup."
                        )
                        try:
                            await coord.finalize_checklist_card(
                                failed=bool(coord.last_agy_error or self.last_agy_error),
                                timed_out=bool(coord.timed_out),
                            )
                        except Exception:
                            pass
                        if coord.status_msg:
                            try:
                                await coord.status_msg.delete()
                            except Exception:
                                pass
                        timer.finish("DEFERRED_BG_TASK")
                        return ""

        if is_settle_reinvocation and pre_settle_text:
            from tools.bridge_stream import reconcile_step_segments
            from tools.task_settle import is_substantive_response
            if is_substantive_response(final_text):
                final_text = reconcile_step_segments(pre_settle_text, final_text)

        if not deliver_output:
            try:
                await coord.finalize_checklist_card(
                    failed=bool(coord.last_agy_error or self.last_agy_error),
                    timed_out=bool(coord.timed_out),
                )
            except Exception:
                pass
            timer.finish("SETTLED_REINVOCATION" if is_settle_reinvocation else "SUCCESS")
            return final_text

        try:
            await coord.finalize_checklist_card(
                failed=bool(coord.last_agy_error or self.last_agy_error),
                timed_out=bool(coord.timed_out),
            )
        except Exception:
            pass

        # Deliver response output to Discord
        await deliver_turn_output(
            output_text=final_text,
            status_msg=coord.status_msg,
            reply_target=reply_target,
            mode=self.mode,
            channel_id=self.channel_id,
            conv_id=self.conv_id,
            turn_start_time=turn_start_time,
            button_choice_fn=button_choice_fn,
            quick_choice_view_cls=quick_choice_view_cls,
            delivery_target=coord.delivery_target,
            escalated_to_thread=coord.escalated_to_thread,
            notify_root_channel=coord.notify_root_channel,
            thread_jump_url=coord.thread_jump_url,
            is_last_word=is_last_word,
            last_word_bot_id=last_word_bot_id,
            last_word_bot_name=last_word_bot_name,
            last_word_streak=last_word_streak,
            is_physical_mention=is_physical_mention,
            timer=timer,
            is_ambient_chime_in=is_ambient_chime_in,
            source_prompt=prompt,
        )
        return final_text


class PersistentDaemonManager:
    """Manages the lifecycle of dedicated persistent workers."""

    def __init__(self):
        self.workers: dict[int, PersistentChannelWorker] = {}
        self.reaper_task: asyncio.Task | None = None
        self._recycling: bool = False
        for cid, cfg in DEDICATED_CHANNEL_CONFIGS.items():
            self.workers[cid] = PersistentChannelWorker(
                channel_id=cid,
                name=cfg["name"],
                mode=cfg["mode"],
                sess_key=cfg["sess_key"],
                always_warm=cfg.get("always_warm", cid == TARGET_CHANNEL_ID),
            )

    def is_dedicated_channel(self, channel_id: int | str) -> bool:
        if not is_persistent_daemons_enabled():
            return False
        return is_dedicated_channel(channel_id)

    def get_worker(self, channel_id: int | str) -> PersistentChannelWorker | None:
        try:
            cid = int(channel_id)
        except (ValueError, TypeError):
            return None
        return self.workers.get(cid)

    async def reap_idle_workers(self, idle_timeout: float | None = None) -> list[str]:
        """Reap any non-primary persistent workers that have been idle past timeout."""
        reaped: list[str] = []
        now_ts = time.time()
        for w in self.workers.values():
            try:
                if await w.reap_if_idle(now=now_ts, idle_timeout=idle_timeout):
                    reaped.append(w.name)
            except Exception as err:
                print(f"[BridgeDaemon] ⚠️ Error checking/reaping idle worker #{w.name}: {err}")
        if reaped:
            try:
                record_daemon_pids([
                    w.proc.pid
                    for w in self.workers.values()
                    if w.proc and w.proc.pid and w.proc.returncode is None
                ])
            except Exception:
                pass
        return reaped

    async def rewarm_dead_always_warm_workers(self) -> list[str]:
        """Re-warm any always_warm persistent workers whose subprocess exited unexpectedly."""
        if not is_persistent_daemons_enabled():
            return []
        if getattr(self, "_recycling", False):
            return []
        rewarmed: list[str] = []
        for w in self.workers.values():
            if not getattr(w, "always_warm", w.channel_id == TARGET_CHANNEL_ID):
                continue
            if w.lock.locked() or w.start_lock.locked():
                continue
            is_dead = (
                (not w.is_ready)
                or (w.proc is None)
                or (getattr(w.proc, "returncode", None) is not None)
            )
            if not is_dead:
                continue
            print(f"[BridgeDaemon] 🔄 Always-warm worker #{w.name} exited unexpectedly; re-warming...")
            stderr_blob = "\n".join(getattr(w, "recent_stderr", ()) or ())
            if getattr(w, "last_agy_error", None):
                stderr_blob = f"{stderr_blob}\n{w.last_agy_error}"
            missing_conv_detected = is_conversation_not_found_error(stderr_blob)
            if not missing_conv_detected and w.conv_id:
                if getattr(w, "_last_crashed_conv_id", None) == w.conv_id:
                    w._conv_crash_count = getattr(w, "_conv_crash_count", 0) + 1
                else:
                    w._last_crashed_conv_id = w.conv_id
                    w._conv_crash_count = 1
                if w._conv_crash_count >= 2:
                    missing_conv_detected = True
                    print(
                        f"[BridgeDaemon] 🧹 Always-warm worker #{w.name} crashed {w._conv_crash_count}x "
                        f"on conv={w.conv_id}; purging dead conversation ID before re-warming fresh."
                    )
            elif missing_conv_detected:
                print(
                    f"[BridgeDaemon] 🧹 Always-warm worker #{w.name} reported missing conversation ID "
                    f"(conv={w.conv_id}); purging session before re-warming fresh."
                )

            if missing_conv_detected:
                w.conv_id = None
                w._conv_crash_count = 0
                w._last_crashed_conv_id = None
                clear_channel_session_id(w.channel_id, w.mode)

            if hasattr(w, "recent_stderr"):
                w.recent_stderr.clear()
            w.last_agy_error = None
            try:
                if w.proc is not None and getattr(w.proc, "returncode", None) is None:
                    await w.shutdown()
                await w.start()
                rewarmed.append(w.name)
            except Exception as err:
                err_text = f"{err}\n" + "\n".join(getattr(w, "recent_stderr", ()) or ())
                if is_conversation_not_found_error(err_text):
                    print(
                        f"[BridgeDaemon] 🧹 Re-warm for #{w.name} hit missing conversation error; "
                        "clearing session and retrying fresh..."
                    )
                    w.conv_id = None
                    w._conv_crash_count = 0
                    w._last_crashed_conv_id = None
                    if hasattr(w, "recent_stderr"):
                        w.recent_stderr.clear()
                    clear_channel_session_id(w.channel_id, w.mode)
                    try:
                        await w.start()
                        rewarmed.append(w.name)
                        continue
                    except Exception as retry_err:
                        err = retry_err
                print(f"[BridgeDaemon] ⚠️ Failed to re-warm always-warm worker #{w.name}: {err}")
        return rewarmed

    async def _reaper_loop(self, interval: float = 60.0):
        """Background periodic task that reaps idle secondary workers and re-warms dead always-warm workers."""
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.reap_idle_workers()
                    await self.rewarm_dead_always_warm_workers()
                except Exception as err:
                    print(f"[BridgeDaemon] ⚠️ Error in reaper loop tick: {err}")
        except asyncio.CancelledError:
            pass

    async def start_all(self, include_classifier: bool | None = None):
        """Warm up primary always-warm persistent daemons on bot ready and start idle reaper."""
        if not is_persistent_daemons_enabled():
            print("[BridgeDaemon] Persistent worker daemons disabled in runtime rules.")
            return
        if self.reaper_task is None or self.reaper_task.done():
            try:
                self.reaper_task = asyncio.create_task(self._reaper_loop())
            except RuntimeError:
                pass
        warm_workers = [
            w
            for w in self.workers.values()
            if getattr(w, "always_warm", w.channel_id == TARGET_CHANNEL_ID)
            or (w.proc is not None and getattr(w.proc, "returncode", None) is None)
        ]
        tasks = [w.start() for w in warm_workers]
        run_classifier = (
            include_classifier
            if include_classifier is not None
            else (os.getenv("TESTING") != "1")
        )
        if run_classifier:
            try:
                from tools.classifier import warm_classifier

                tasks.append(asyncio.to_thread(warm_classifier.start))
            except Exception as e:
                print(f"[BridgeDaemon] ⚠️ Failed to warm warm_classifier: {e}")
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for w, res in zip(warm_workers, results[: len(warm_workers)]):
            if isinstance(res, Exception):
                print(f"[BridgeDaemon] ⚠️ Failed to warm worker #{w.name}: {res}")
        if run_classifier and len(results) > len(warm_workers):
            warm_res = results[-1]
            if isinstance(warm_res, Exception):
                print(f"[BridgeDaemon] ⚠️ Failed to warm warm_classifier: {warm_res}")

    async def shutdown_all(self, include_classifier: bool | None = None):
        """Cleanly terminate all persistent workers before bridge reload."""
        if self.reaper_task and not self.reaper_task.done():
            self.reaper_task.cancel()
            try:
                await self.reaper_task
            except (asyncio.CancelledError, Exception):
                pass
        self.reaper_task = None
        tasks = [w.shutdown() for w in self.workers.values()]
        run_classifier = (
            include_classifier
            if include_classifier is not None
            else (os.getenv("TESTING") != "1")
        )
        if run_classifier:
            try:
                from tools.classifier import warm_classifier

                tasks.append(asyncio.to_thread(warm_classifier.shutdown))
            except Exception as e:
                print(f"[BridgeDaemon] ⚠️ Failed to shutdown warm_classifier: {e}")
        await asyncio.gather(*tasks, return_exceptions=True)

    async def recycle_worker(self, channel_id: int | str, new_conv_id: str | None = None):
        """Recycle a specific persistent worker."""
        worker = self.get_worker(channel_id)
        if worker:
            await worker.recycle(new_conv_id=new_conv_id)

    async def recycle_all(self, include_classifier: bool | None = None):
        """Recycle all persistent workers (e.g. after model switch)."""
        tasks = [
            w.recycle()
            if (
                getattr(w, "always_warm", w.channel_id == TARGET_CHANNEL_ID)
                or (w.proc is not None and getattr(w.proc, "returncode", None) is None)
            )
            else w.shutdown()
            for w in self.workers.values()
        ]
        run_classifier = (
            include_classifier
            if include_classifier is not None
            else (os.getenv("TESTING") != "1")
        )
        if run_classifier:
            try:
                from tools.classifier import warm_classifier

                tasks.append(asyncio.to_thread(warm_classifier.recycle))
            except Exception as e:
                print(f"[BridgeDaemon] ⚠️ Failed to recycle warm_classifier: {e}")
        await asyncio.gather(*tasks, return_exceptions=True)

    async def proactive_nightly_recycle(self, include_classifier: bool | None = None):
        """Proactively recycle and re-warm persistent workers overnight (e.g. during 2:00 AM PT rollover).

        Immediately terminates yesterday's workers, boots fresh warm sessions for always_warm (or active) workers,
        and evicts their session keys from pending reset_session_keys so the first morning turns incur 0ms reset penalty.
        """
        from tools.bridge_state import reset_session_meta, remove_reset_session_key
        import tools.bridge_runner as br

        async def _recycle_one(w):
            try:
                old_cid = w.conv_id
                was_running = w.proc is not None and getattr(w.proc, "returncode", None) is None
                is_always_warm = getattr(w, "always_warm", w.channel_id == TARGET_CHANNEL_ID)
                reset_session_meta(w.sess_key)
                if is_always_warm or was_running:
                    await w.recycle(new_conv_id=None)
                else:
                    await w.shutdown()
                    w.conv_id = None
                # Ensure reset_session_keys is cleared for this persistent worker
                if hasattr(br, "reset_session_keys"):
                    br.reset_session_keys.discard(w.sess_key)
                remove_reset_session_key(w.sess_key)
                print(f"[BridgeDaemon] 🌙 Proactively recycled & warmed worker #{w.name} overnight (old_conv={old_cid}, new_conv={w.conv_id}).")
            except Exception as err:
                print(f"[BridgeDaemon] ⚠️ Error recycling worker #{w.name} during overnight rollover: {err}")

        self._recycling = True
        try:
            tasks = [_recycle_one(w) for w in self.workers.values()]
            run_classifier = (
                include_classifier
                if include_classifier is not None
                else (os.getenv("TESTING") != "1")
            )
            if run_classifier:
                try:
                    from tools.classifier import warm_classifier

                    tasks.append(asyncio.to_thread(warm_classifier.recycle))
                except Exception as err:
                    print(f"[BridgeDaemon] ⚠️ Error recycling warm_classifier during overnight rollover: {err}")
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._recycling = False


# Global singleton daemon manager
daemon_manager = PersistentDaemonManager()


async def warmup_persistent_daemons():
    """Ensure dedicated persistent daemons are warmed up and ready before turn execution."""
    if os.getenv("TESTING") == "1" or not is_persistent_daemons_enabled():
        return
    await daemon_manager.start_all()


def ensure_persistent_daemons_running():
    """Ensure dedicated persistent daemons are warmed up in the background (legacy sync entrypoint)."""
    if os.getenv("TESTING") == "1" or not is_persistent_daemons_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(daemon_manager.start_all())
    except RuntimeError:
        pass

