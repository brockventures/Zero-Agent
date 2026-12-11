# ruff: noqa
"""
Zero Discord Bridge - Process Execution & PTY Engine Module
Encapsulates subprocess lifecycle, pseudo-terminal (PTY) allocation,
JSON stream parsing, mid-turn steering, and output delivery.
"""

import asyncio
import json
import os
import pty
import re
import select
import signal
import sys
import time
from pathlib import Path as Path
import discord

from tools.bridge_formatting import extract_agent_response
from tools.bridge_safety import classify_outbound_response
from tools.bridge_state import (
    TARGET_CHANNEL_ID,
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
    sync_credentials,
    record_in_flight,
    consume_pending_choice_button_turn,
    PersistentSessionKeySet,
    get_reset_session_keys,
)

PRINT_TIMEOUT = os.getenv("AGY_PRINT_TIMEOUT", "4h")

# Global execution & steering tracking
active_master_fd = None
active_proc = None
ext_active_proc = None
ext_active_master_fd = None
from tools.bridge_engine import (
    TurnCoordinator,
    channel_active_procs,
    channel_active_prompts,
    channel_active_reply_targets,
    clear_channel_turn_phase,
    steering_channels,
    resolve_channel_label,
    register_active_presence,
    set_channel_turn_phase,
)
from tools.bridge_steering import purge_channel_steers
reset_session_keys = PersistentSessionKeySet(get_reset_session_keys())    # session keys (persisted to disk) to reset on next turn
thread_active_tasks = {}     # thread_id -> asyncio.Task


from tools.bridge_pipeline import (
    find_new_artifacts as find_new_artifacts,
    prepare_turn_prompt,
    deliver_turn_output,
    TurnTimer,
)
from tools.bridge_stream import (
    AgyStreamParser,
    harvest_transcript_response as harvest_transcript_response,
)


def kill_process_tree(proc, sig=signal.SIGTERM):
    """Safely terminate a subprocess and its entire process group."""
    if not proc or proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    except Exception:
        try:
            proc.send_signal(sig)
        except Exception:
            pass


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


async def execute_agy_turn(
    prompt: str,
    status_msg: discord.Message | None,
    reply_target: discord.Message | discord.TextChannel | discord.Thread,
    attachments: list[str],
    mode: str = "home",
    channel_id: int = TARGET_CHANNEL_ID,
    author_name: str = "",
    apply_presence_fn = None,
    button_choice_fn = None,
    quick_choice_view_cls = None,
    is_last_word: bool = False,
    last_word_bot_id: str = None,
    last_word_bot_name: str = None,
    last_word_streak: int = 0,
    queued_at: float | None = None,
    is_settle_reinvocation: bool = False,
    is_physical_mention: bool = False,
    model_override: str | None = None,
    pre_settle_text: str | None = None,
    is_ambient_chime_in: bool = False,
    from_choice_button: bool = False,
):
    """Execute a single agy CLI turn with streaming status and output delivery."""
    global active_proc, active_master_fd, ext_active_proc, ext_active_master_fd, reset_session_keys
    if isinstance(reply_target, discord.Thread) and getattr(reply_target, "id", None) is not None:
        channel_id = int(reply_target.id)
    elif (
        isinstance(getattr(reply_target, "channel", None), discord.Thread)
        and getattr(reply_target.channel, "id", None) is not None
    ):
        channel_id = int(reply_target.channel.id)
    channel_active_reply_targets[channel_id] = reply_target
    from_choice_button = bool(
        from_choice_button
        or getattr(reply_target, "from_choice_button", False)
        or (
            mode == "home"
            and isinstance(getattr(reply_target, "content", None), str)
            and getattr(reply_target, "content", "").startswith("🔘 **Selected:**")
        )
        or (mode == "home" and consume_pending_choice_button_turn(channel_id, prompt))
    )

    # Thread Escalation State (Home Turf Root Channel Only) - preserved across retry attempts
    from tools.bridge_daemons import daemon_manager, is_conversation_not_found_error
    if daemon_manager.is_dedicated_channel(channel_id) and not model_override:
        worker = daemon_manager.get_worker(channel_id)
        if worker:
            try:
                return await worker.execute_turn(
                    prompt=prompt,
                    status_msg=status_msg,
                    reply_target=reply_target,
                    attachments=attachments,
                    mode=mode,
                    channel_id=channel_id,
                    author_name=author_name,
                    apply_presence_fn=apply_presence_fn,
                    button_choice_fn=button_choice_fn,
                    quick_choice_view_cls=quick_choice_view_cls,
                    is_last_word=is_last_word,
                    last_word_bot_id=last_word_bot_id,
                    last_word_bot_name=last_word_bot_name,
                    last_word_streak=last_word_streak,
                    queued_at=queued_at,
                    is_settle_reinvocation=is_settle_reinvocation,
                    is_physical_mention=is_physical_mention,
                    pre_settle_text=pre_settle_text,
                    is_ambient_chime_in=is_ambient_chime_in,
                    from_choice_button=from_choice_button,
                )
            except Exception as pe:
                if channel_id in steering_channels:
                    steering_channels.discard(channel_id)
                    print(f"[BridgeRunner] 🧭 Mid-turn steering: discarded cancelled turn for channel {channel_id}.")
                    return
                print(f"[BridgeRunner] ⚠️ Persistent daemon turn error in channel {channel_id}: {pe}. Ensuring worker recycled & falling back to dynamic execution...")
                try:
                    await worker.recycle()
                except Exception:
                    pass
            finally:
                channel_active_reply_targets.pop(channel_id, None)

    ch_name_label = getattr(reply_target.channel, "name", "") if (reply_target and hasattr(reply_target, "channel")) else str(channel_id)
    timer = TurnTimer(
        channel_id=channel_id,
        channel_name=ch_name_label,
        queued_at=queued_at,
    )

    escalated_to_thread = False
    delivery_target = reply_target
    notify_root_channel = None
    thread_jump_url = None
    thread = None
    rules = get_runtime_rules()
    escalation_seconds = float(rules.get("auto_thread_escalation_seconds", 180.0))
    escalation_enabled = rules.get("auto_thread_escalation_enabled", True)

    max_retries = 2
    forced_retry_model: str | None = None
    force_fresh_conv: bool = False
    retry_checklist_msg = None
    for attempt in range(max_retries + 1):
        sync_credentials()
        master_fd, slave_fd = pty.openpty()
        cmd = ["agy", "--add-dir=/workspace"]

        is_ephemeral_override = bool(model_override and daemon_manager.is_dedicated_channel(channel_id))
        conv_id = None if (is_ephemeral_override or force_fresh_conv) else get_channel_session_id(channel_id, mode)
        sess_key = "home" if (mode == "home" and int(channel_id) == TARGET_CHANNEL_ID) else str(channel_id)

        timer.mark_compaction_start()
        current_turns = increment_session_turn(sess_key)
        should_compact, compact_reason = check_compaction_needed(conv_id, current_turns)
        eng_carry_block = ""

        if should_compact or (sess_key in reset_session_keys):
            if sess_key in reset_session_keys:
                reset_session_keys.remove(sess_key)
            old_conv_id = conv_id
            reset_session_meta(sess_key)
            clear_channel_session_id(channel_id, mode)
            conv_id = None
            if old_conv_id:
                if mode == "home":
                    try:
                        from tools.session_summarizer import generate_summary, get_carryforward_context
                        await asyncio.to_thread(generate_summary, conv_id=old_conv_id, sess_key=sess_key)
                        carry_ctx = await asyncio.to_thread(get_carryforward_context, sess_key=sess_key)
                        if carry_ctx:
                            prompt = f"[PREVIOUS SESSION CARRY-FORWARD CONTEXT]:\n{carry_ctx}\n\n[CURRENT USER PROMPT]: {prompt}"
                            print(f"[BridgeRunner] 🔄 Auto-compacted home session for {sess_key} ({compact_reason or 'manual reset'}) and injected carry-forward context.")
                    except Exception as e:
                        print(f"[BridgeRunner] Error injecting carry-forward context: {e}")
                else:
                    try:
                        from tools.session_summarizer import generate_summary, get_engineering_carryforward_context
                        await asyncio.to_thread(generate_summary, conv_id=old_conv_id, sess_key=sess_key)
                        eng_ctx = await asyncio.to_thread(get_engineering_carryforward_context, sess_key=sess_key)
                        if eng_ctx:
                            eng_carry_block = f"\n[PREVIOUS SESSION ENGINEERING DELTA]:\n{eng_ctx}\n\n"
                        print(f"[BridgeRunner] 🔄 Auto-compacted external session for channel {sess_key} ({compact_reason}) and generated engineering carry-forward.")
                    except Exception as ce:
                        print(f"[BridgeRunner] Error injecting external carry-forward: {ce}")
        timer.mark_compaction_end()

        if conv_id:
            cmd.append(f"--conversation={conv_id}")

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
                print(f"[BridgeRunner] Warning pre-resolving message reference {ref_id}: {fe}")

        turn_prompt = await asyncio.to_thread(
            prepare_turn_prompt,
            prompt=prompt,
            mode=mode,
            channel_id=channel_id,
            sess_key=sess_key,
            author_name=author_name,
            reply_target=reply_target,
            eng_carry_block=eng_carry_block,
        )
        timer.mark_ctx_end()

        cmd.extend([
            f"-p={turn_prompt}",
            "--output-format=stream-json",
            "--dangerously-skip-permissions",
            f"--print-timeout={PRINT_TIMEOUT}"
        ])

        from tools.bridge_models import (
            get_channel_model_override,
            get_fallback_model,
            is_model_error,
            list_available_models,
        )
        active_model = (
            forced_retry_model
            or model_override
            or get_channel_runtime_model(channel_id)
            or get_channel_model_override(channel_id, ch_name_label)
            or get_active_model()
        )
        if active_model:
            cmd.append(f"--model={active_model}")

        if mode == "home":
            update_beacon("PROCESSING", prompt, channel_id=channel_id)

        ch_title = resolve_channel_label(reply_target, fallback_name=ch_name_label)
        turn_text = register_active_presence(channel_id, ch_title)

        output_chunks = []
        auth_detected = False
        turn_start_time = time.time()

        # Record in-flight turn for restart recovery
        if mode == "home":
            record_in_flight(
                channel_id=channel_id,
                prompt=prompt,
                conv_id=conv_id,
                status_msg_id=status_msg.id if status_msg else None,
                from_choice_button=from_choice_button,
            )

        timer.mark_boot_start()
        coord = None
        proc = None
        purge_channel_steers(channel_id)
        clear_channel_turn_phase(channel_id)
        set_channel_turn_phase(channel_id, "starting")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd="/workspace",
                env={**os.environ, "DISCORD_CHANNEL_ID": str(channel_id)},
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True
            )
            os.close(slave_fd)
            timer.mark_boot_end()
            timer.mark_send()
            _fire_presence(apply_presence_fn, custom_activity=turn_text, status_override="dnd")
            channel_active_procs[channel_id] = proc
            channel_active_prompts[channel_id] = prompt
            channel_active_reply_targets[channel_id] = reply_target
            try:
                record_in_flight(
                    channel_id=channel_id,
                    prompt=prompt,
                    conv_id=conv_id,
                    status_msg_id=status_msg.id if status_msg else None,
                    pid=proc.pid,
                    from_choice_button=from_choice_button,
                )
            except Exception:
                pass
            if mode == "home" and channel_id == TARGET_CHANNEL_ID:
                active_proc = proc
            elif mode == "external":
                ext_active_proc = proc

            coord = TurnCoordinator(
                channel_id=channel_id,
                prompt=prompt,
                mode=mode,
                reply_target=delivery_target,
                status_msg=status_msg,
                conv_id=conv_id,
                escalated_to_thread=escalated_to_thread,
                thread=thread,
                notify_root_channel=notify_root_channel,
                thread_jump_url=thread_jump_url,
                disable_checklist=bool(is_settle_reinvocation),
                initial_checklist_message=retry_checklist_msg,
            )
            stream_parser = AgyStreamParser(conv_id=conv_id)
            step_idle_timeout = float(rules.get("turn_step_idle_seconds", 150.0))
            turn_timeout_seconds = float(rules.get("turn_watchdog_seconds", 300.0))
            agent_done_window = float(rules.get("agent_done_cutoff_seconds", 15.0))
            max_turn_ceiling = float(rules.get("turn_max_ceiling_seconds", 0.0))
            early_ack_enabled = bool(rules.get("early_ack_enabled", False))
            early_ack_seconds = float(rules.get("early_ack_seconds", 180.0))
            timed_out = False
            is_hard_ceiling = False
            init_received = False
            line_buffer = ""

            while True:
                r, _, _ = await asyncio.to_thread(select.select, [master_fd], [], [], 0.1)

                # Post-result & completion drain cutoff
                if coord.result_received_at is not None or coord.agent_response_done_at is not None:
                    is_cutoff, trigger_label = await asyncio.to_thread(
                        coord.evaluate_completion_cutoffs,
                        agent_done_window=agent_done_window,
                    )
                else:
                    is_cutoff, trigger_label = False, ""
                if is_cutoff:
                    print(f"[BridgeRunner] ⏱️ {trigger_label} cutoff reached, but PTY held open (PID {proc.pid}). Terminating to drain output...")
                    kill_process_tree(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except (asyncio.TimeoutError, Exception):
                        kill_process_tree(proc, signal.SIGKILL)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except Exception:
                            pass
                    break

                # Early wedge detection: If process tree has been completely silent for >= 45s, probe kernel wait states
                if await asyncio.to_thread(
                    coord.probe_process_wedge,
                    proc.pid,
                    output_snippet="".join(output_chunks[-5:]),
                ):
                    timed_out = True
                    kill_process_tree(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except (asyncio.TimeoutError, Exception):
                        kill_process_tree(proc, signal.SIGKILL)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except Exception:
                            pass
                    break

                # Bridge-level turn watchdog: enforces activity-renewed progress lease
                is_timeout, reason = await asyncio.to_thread(
                    coord.check_watchdog_timeout,
                    step_idle_timeout=step_idle_timeout,
                    turn_timeout_seconds=turn_timeout_seconds,
                    max_turn_ceiling=max_turn_ceiling,
                    proc_pid=proc.pid,
                )
                if is_timeout:
                    print(f"[BridgeRunner] ⏱️ Turn watchdog exceeded ({reason}) for PID {proc.pid} in channel {channel_id}. Terminating...")
                    timed_out = True
                    is_hard_ceiling = coord.is_hard_ceiling
                    kill_process_tree(proc, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.5)
                    except (asyncio.TimeoutError, Exception):
                        kill_process_tree(proc, signal.SIGKILL)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=0.5)
                        except Exception:
                            pass
                    break

                # Dynamic Escalation to Discord Thread (#zero-chat root only)
                if await coord.check_thread_escalation(proc, escalation_enabled, escalation_seconds):
                    escalated_to_thread = coord.escalated_to_thread
                    delivery_target = coord.delivery_target
                    status_msg = coord.status_msg
                    thread = coord.thread
                    notify_root_channel = coord.notify_root_channel
                    thread_jump_url = coord.thread_jump_url
                    active_proc = None

                # Early ack check (e.g. check-in after early_ack_seconds during long tool execution)
                await coord.maybe_send_early_ack(
                    stream_parser=stream_parser,
                    timer=timer,
                    early_ack_enabled=early_ack_enabled,
                    early_ack_seconds=early_ack_seconds,
                )

                if master_fd in r:
                    try:
                        data = os.read(master_fd, 8192)
                        if not data:
                            break
                        text = data.decode("utf-8", errors="replace")
                        output_chunks.append(text)
                        line_buffer += text

                        # Touch liveness beacon so long active turns never trip false wedge alerts
                        coord.touch_activity()
                        coord.maybe_touch_beacon()

                        # Extract current progress/action from stream-json or raw text using robust line buffering
                        while "\n" in line_buffer:
                            line, line_buffer = line_buffer.split("\n", 1)
                            ev = coord.handle_line(line, stream_parser=stream_parser, timer=timer)
                            if ev and (ev.get("event") == "init" or ev.get("type") == "init"):
                                init_received = True

                        await coord.sync_checklist_card()
                        status_msg = coord.status_msg

                        await coord.maybe_send_early_ack(
                            stream_parser=stream_parser,
                            timer=timer,
                            early_ack_enabled=early_ack_enabled,
                            early_ack_seconds=early_ack_seconds,
                        )

                        # Throttle progress updates to Discord (every 1.5s)
                        ticker_enabled = rules.get("live_status_ticker_enabled", False)
                        await coord.update_status_ticker(ticker_enabled=ticker_enabled)
                        status_msg = coord.status_msg

                        # Detect Google OAuth URL on uninitialized raw terminal boot
                        if not init_received and not auth_detected:
                            for raw_l in text.splitlines():
                                raw_s = raw_l.strip()
                                if raw_s.startswith("Please visit this URL to authorize:"):
                                    clean_l = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw_s)
                                    auth_url_match = re.search(r"(https://accounts\.google\.com/o/oauth2/auth[^\s\x1b]+)", clean_l)
                                    if auth_url_match:
                                        auth_detected = True
                                        active_master_fd = master_fd
                                        url = auth_url_match.group(1)
                                        await reply_target.reply(
                                            f"🔑 **Google Authentication Required**\n\n1. Open this link: [Authorize Antigravity]({url})\n2. Log in and approve access.\n3. **Paste the authorization code directly in this channel within 60 seconds.**"
                                        )
                    except OSError:
                        break
                    if proc.returncode is not None:
                        break
                else:
                    if proc.returncode is not None:
                        break
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=0.05)
                    except asyncio.TimeoutError:
                        pass

            # Parse any remaining line fragment in line_buffer
            if line_buffer.strip():
                line_s = line_buffer.strip()
                ev = coord.handle_line(line_s, stream_parser=stream_parser, timer=timer)
                if ev and (ev.get("event") == "init" or ev.get("type") == "init"):
                    init_received = True
                await coord.sync_checklist_card()
                status_msg = coord.status_msg

            if not auth_detected:
                while True:
                    r, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r or master_fd not in r:
                        break
                    try:
                        data = os.read(master_fd, 8192)
                        if not data:
                            break
                        output_chunks.append(data.decode("utf-8", errors="replace"))
                    except OSError:
                        break
                try:
                    os.close(master_fd)
                except OSError:
                    pass
                kill_process_tree(proc, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except (asyncio.TimeoutError, Exception):
                    kill_process_tree(proc, signal.SIGKILL)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        pass
            else:
                def _reset_active_fd():
                    global active_master_fd
                    if active_master_fd == master_fd:
                        try:
                            os.close(master_fd)
                        except OSError:
                            pass
                        active_master_fd = None
                asyncio.get_event_loop().call_later(65, _reset_active_fd)
                if coord is not None:
                    try:
                        await coord.finalize_checklist_card(failed=True, timed_out=False)
                    except Exception:
                        pass
                return

        except Exception:
            if coord is not None:
                try:
                    await coord.finalize_checklist_card(
                        failed=True,
                        timed_out=bool(coord.timed_out),
                    )
                except Exception:
                    pass
            raise
        finally:
            try:
                from tools.bridge_handlers import record_unconsumed_steers_on_turn_exit
                record_unconsumed_steers_on_turn_exit(channel_id)
            except Exception:
                pass
            if coord is not None:
                coord.teardown(proc=proc, br_module=sys.modules[__name__])
            clear_channel_turn_phase(channel_id)
            try:
                purge_channel_steers(channel_id)
            except Exception:
                pass
            channel_active_reply_targets.pop(channel_id, None)
            if mode == "home" and channel_id == TARGET_CHANNEL_ID:
                active_proc = None
            elif mode == "external":
                ext_active_proc = None

            _fire_presence(apply_presence_fn)

        if channel_id in steering_channels:
            steering_channels.discard(channel_id)
            if coord is not None:
                try:
                    await coord.handoff_checklist_for_steering()
                except Exception:
                    pass
            for fpath in attachments:
                try:
                    os.unlink(fpath)
                except Exception:
                    pass
            return

        full_raw = "".join(output_chunks).strip()
        active_cid = get_channel_session_id(channel_id, mode) or conv_id
        final_text_peek = extract_agent_response(full_raw, conv_id=active_cid)
        peek_cls = classify_outbound_response(final_text_peek, mode=mode)
        has_substantive = peek_cls.kind in ("text", "react_only")

        # Only treat auth/stall errors as retryable if the turn actually failed without producing a substantive response.
        # Never discard and retry a successfully generated turn just because tool logs contained a timeout string!
        is_transient_auth = (not has_substantive) and any(sig.lower() in full_raw.lower() for sig in [
            "Eligibility check failed",
            "failed to get profile picture",
            "failed to get user info",
            "authentication failed or timed out",
            "timeout waiting for response"
        ])
        is_transient_model_err = (not has_substantive) and is_model_error(full_raw)
        is_retryable_stall = (not has_substantive) and timed_out and not is_hard_ceiling
        is_transient_stream_drop = (not has_substantive) and (
            "the stream was interrupted" in full_raw.lower()
            or "transient upstream api error" in full_raw.lower()
        )
        is_missing_conv_err = is_conversation_not_found_error(full_raw) and (
            (not has_substantive)
            or (not init_received)
            or (proc is not None and getattr(proc, "returncode", None) not in (0, None))
        )
        if (
            is_transient_auth
            or is_transient_model_err
            or is_retryable_stall
            or is_transient_stream_drop
            or is_missing_conv_err
        ) and attempt < max_retries:
            if is_missing_conv_err:
                if not is_ephemeral_override:
                    clear_channel_session_id(channel_id, mode)
                force_fresh_conv = True
                conv_id = None
                print(
                    f"[BridgeRunner] 🧹 Missing/expired conversation ID detected on attempt {attempt+1}/{max_retries} "
                    f"for channel {channel_id}; cleared session and retrying fresh without --conversation."
                )
            if is_transient_model_err and attempt >= 1 and active_model:
                avail_now = await asyncio.to_thread(list_available_models, True)
                fb_cand = get_fallback_model(avail_now, exclude=active_model) if avail_now else None
                if fb_cand:
                    forced_retry_model = fb_cand
                    print(f"[BridgeRunner] ⚠️ CLI rejected {active_model} on retry; falling back to {fb_cand} for final attempt.")
            reason_label = (
                "Expired session, starting fresh"
                if is_missing_conv_err
                else (
                    "Upstream stream interruption"
                    if is_transient_stream_drop
                    else (
                        "Step inactivity / API stall"
                        if is_retryable_stall
                        else ("Transient CLI model registry hiccup" if is_transient_model_err else "Transient Google auth/API handshake hiccup")
                    )
                )
            )
            backoff_s = 0.2 if is_missing_conv_err else (attempt + 1) * 2.0
            print(f"[BridgeRunner] 🔄 {reason_label} on attempt {attempt+1}/{max_retries}. Retrying in {backoff_s:.1f}s...")
            if coord is not None:
                try:
                    retry_checklist_msg = await coord.prepare_checklist_for_retry(
                        reason=reason_label
                    )
                except Exception:
                    pass
            if status_msg:
                try:
                    await status_msg.edit(content=f"⏳ *{reason_label}, retrying... ({attempt+1}/{max_retries})*")
                except Exception:
                    pass
            sync_credentials()
            await asyncio.sleep(backoff_s)
            continue

        # Clean up temporary attachment files
        for fpath in attachments:
            try:
                os.unlink(fpath)
            except Exception:
                pass
        break

    full_raw = "".join(output_chunks).strip()
    if (is_transient_auth or is_transient_model_err) and not coord.last_agy_error:
        coord.last_agy_error = {
            "type": "auth_eligibility_failure",
            "message": "Google account authentication / eligibility handshake timed out upstream.",
            "raw": full_raw[:400],
        }
    active_cid = get_channel_session_id(channel_id, mode) or conv_id
    final_text = extract_agent_response(full_raw, conv_id=active_cid)

    # Fallback to on-disk transcript, leak scrubbing, or error beacon via TurnCoordinator
    final_text, _ = coord.harvest_fallback(
        final_text,
        active_cid=active_cid,
        proc=proc,
        turn_timeout_seconds=turn_timeout_seconds,
    )

    if coord.timed_out:
        timer.status = "TIMEOUT"
    elif coord.last_agy_error or (proc and proc.returncode == 3):
        timer.status = "ERROR_3_MODEL_API"
    elif proc and proc.returncode not in (0, None):
        timer.status = f"ERROR_{proc.returncode}"

    if is_settle_reinvocation and pre_settle_text:
        from tools.bridge_stream import reconcile_step_segments
        from tools.task_settle import is_substantive_response
        if is_substantive_response(final_text):
            final_text = reconcile_step_segments(pre_settle_text, final_text)

    proc_rc = getattr(proc, "returncode", None) if proc else None
    is_post_result_sigterm = (
        (
            coord.result_received_at is not None
            or coord.agent_response_done_at is not None
        )
        and proc_rc in (-15, 143, 255, -9, 137)
        and not (timed_out or coord.timed_out)
        and not coord.wedged_diagnostic
        and not coord.last_agy_error
    )
    is_turn_failed = bool(
        coord.last_agy_error
        or coord.wedged_diagnostic
        or (proc_rc not in (0, None) and not is_post_result_sigterm)
    )
    try:
        await coord.finalize_checklist_card(
            failed=is_turn_failed,
            timed_out=bool(timed_out or coord.timed_out),
        )
    except Exception:
        pass

    await deliver_turn_output(
        output_text=final_text,
        status_msg=coord.status_msg,
        reply_target=coord.early_ack_msg or reply_target,
        mode=mode,
        channel_id=channel_id,
        conv_id=active_cid,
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
    channel_active_reply_targets.pop(channel_id, None)
