# ruff: noqa: ASYNC230, B023, BLE001, I001, PIE810, PLW0602, RUF013, S110, SIM117, UP041
"""
Zero Discord Bridge - Discord Event Handlers, Routing & Dispatcher Module
Encapsulates all Discord bot event listeners (on_ready, on_message, on_interaction),
interaction buttons, thread turn dispatchers, queue workers, presence management,
and in-place reload execution.

Re-exports ambient and command symbols for 100% backward compatibility.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import signal
import sqlite3
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import discord

from tools.bridge_ambient import (
    PROCESSED_BACKLOG_MSG_IDS,
    channel_last_bot_reply,
    route_external_message,
    warm_channel_history,
)
from tools.bridge_commands import (
    ChoiceButton,  # noqa: F401
    ON_DEMAND_TRIGGERS,
    QuickChoiceView,
    execute_bridge_reload,
    execute_container_restart,  # noqa: F401
    get_pending_reload_request,
    handle_button_choice,  # noqa: F401
    handle_operator_command,
    mark_reload_request_applied,
)
from tools.bridge_state import (
    get_in_flight,
    reap_stale_in_flight_entries,
    DATA_DIR,
    ATTACHMENTS_DIR,  # noqa: F401
    IN_FLIGHT_FILE,
    RESTART_INTENT_FILE,
    SESSIONS_FILE,
    TARGET_CHANNEL_ID,
    FORGE_CHANNEL_ID,
    BASEBALL_CHANNEL_ID,
    BRIEF_CHANNEL_ID,
    OWNER_USER_ID,
    ZERO_USER_ID,
    ZERO_ROLE_ID,
    get_active_agent_role,
    get_primary_channel_id,
    get_runtime_rules,
    update_beacon,
    sync_credentials,
    is_home_channel,
    is_excluded_channel,
    is_reply_to_zero,
    is_vulcan_agent,
    is_ivy_agent,
    is_vulcan_delegated,
    IVY_USER_ID,
    VULCAN_USER_ID,
)
from tools.bridge_checklist import build_interrupted_checklist_view
from tools.bridge_formatting import (
    generate_concise_thread_title,
    format_steering_prompt,
)
from tools.bridge_runner import (
    execute_agy_turn,
    channel_active_procs,
    channel_active_prompts,
    steering_channels,
    thread_active_tasks,
)
from tools.bridge_engine import get_channel_turn_phase
from tools.bridge_steering import (
    cancel_pending_steer,
    enqueue_soft_steer,
    get_hook_drain_timeout_seconds,
    is_hard_abort_directive,
    is_hybrid_steering_enabled,
    is_steer_pending,
    is_steering_disabled,
    peek_pending_steers,
    purge_channel_steers,
)
import tools.bridge_runner as br


BOT_BOOT_TIME = time.time()
BANANA_WATCHER_BOT_ID = 1545924520236290198
PROCESSED_INTERACTIONS = set()
active_turn_task = None
active_status_msg = None
has_notified_ready = False
_fastembed_warmup_task: asyncio.Task | None = None

# Multi-Channel Concurrency State
channel_queues = {}             # channel_id -> asyncio.Queue
channel_worker_tasks = {}       # channel_id -> asyncio.Task (worker daemon loop)
channel_active_tasks = {}       # channel_id -> asyncio.Task (active turn processing)
channel_active_status_msgs = {} # channel_id -> discord.Message
channel_waiting_items: dict[int, dict] = {}
channel_concurrency_semaphore = None
channel_soft_steer_tasks: set[asyncio.Task] = set()
_unconsumed_on_turn_exit: set[str] = set()

FAST_LANE_CHANNEL_IDS = {1561509863018856468, 1562246590943461429, 1544953279664889888}

SEERR_ON_DEMAND_TRIGGERS: dict[str, str] = {
    "/seerr_metadata_healer": "Run the Seerr metadata self-healer using /workspace/tools/sidecars.py seerr_metadata_healer. Report healed collisions or new un-healable TVDB gaps cleanly.",
    "/seerr_heal": "Run the Seerr metadata self-healer using /workspace/tools/sidecars.py seerr_metadata_healer. Report healed collisions or new un-healable TVDB gaps cleanly.",
    "!seerr_metadata_healer": "Run the Seerr metadata self-healer using /workspace/tools/sidecars.py seerr_metadata_healer. Report healed collisions or new un-healable TVDB gaps cleanly.",
}
ON_DEMAND_TRIGGERS.update(SEERR_ON_DEMAND_TRIGGERS)


def is_fast_lane_channel(channel_id: int | str) -> bool:
    """Return True if channel is an interactive or dedicated channel with priority fast-lane routing."""
    try:
        cid = int(channel_id)
    except (ValueError, TypeError):
        return False
    from tools.bridge_daemons import BANANA_STAND_CHANNEL_ID, is_dedicated_channel
    return (
        cid == TARGET_CHANNEL_ID
        or cid == get_primary_channel_id()
        or cid == BANANA_STAND_CHANNEL_ID
        or cid in FAST_LANE_CHANNEL_IDS
        or is_dedicated_channel(channel_id)
    )


def get_channel_queue(channel_id: int | str) -> asyncio.Queue:
    """Get or create dedicated FIFO queue for a specific channel or thread."""
    cid = int(channel_id) if str(channel_id).isdigit() else channel_id
    if cid not in channel_queues:
        channel_queues[cid] = asyncio.Queue()
    return channel_queues[cid]


def get_concurrency_semaphore() -> asyncio.Semaphore:
    """Shared concurrency limiter for background/secondary channels and threads."""
    global channel_concurrency_semaphore
    if channel_concurrency_semaphore is None:
        rules = get_runtime_rules()
        max_workers = int(rules.get("max_parallel_workers", 4))
        channel_concurrency_semaphore = asyncio.Semaphore(max_workers)
    return channel_concurrency_semaphore


def detect_recent_container_oom(window_seconds: float = 900.0) -> str | None:
    """Inspect Host 2 kernel logs for a recent memory cgroup OOM kill in this container."""
    try:
        cgroup_id = None
        cg_path = Path("/proc/1/cgroup")
        if cg_path.exists():
            m = re.search(r"/docker/([0-9a-f]{12,64})", cg_path.read_text(encoding="utf-8", errors="ignore"))
            if m:
                cgroup_id = m.group(1)

        from tools import nas_config
        cmd = "sudo grep -E 'Memory cgroup out of memory|oom-kill:constraint=CONSTRAINT_MEMCG' /var/log/messages 2>/dev/null | tail -n 10"
        rc, out, _ = nas_config.run_ssh(nas_config.HOST_2_IP, cmd, timeout=5)
        if rc != 0 or not out.strip():
            return None

        lines = [ln.strip() for ln in out.strip().splitlines() if ln.strip()]
        from datetime import datetime
        now_ts = time.time()
        matched_proc = None
        for ln in reversed(lines):
            if cgroup_id and ("oom-kill:" in ln) and (cgroup_id[:12] not in ln):
                continue
            ts_m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})", ln)
            if ts_m:
                try:
                    ev_ts = datetime.fromisoformat(ts_m.group(1)).timestamp()
                    if (now_ts - ev_ts) > window_seconds:
                        continue
                except Exception:
                    pass
            km = re.search(r"Killed process \d+ \(([^)]+)\)", ln)
            if km:
                matched_proc = km.group(1)
            elif "oom-kill:" in ln and (not cgroup_id or cgroup_id[:12] in ln):
                tm = re.search(r"task=([^,\s]+)", ln)
                matched_proc = matched_proc or (tm.group(1) if tm else "python3")
                break
        if matched_proc:
            return f"Automatic container restart after hitting Docker memory limit (OOM killer terminated `{matched_proc}`)"
    except Exception as e:
        print(f"[Bridge] Warning checking recent container OOM state: {e}")
    return None


def try_coalesce_pending_turn(
    channel_id: int | str,
    author_id: int | str | None,
    author_name: str | None,
    new_text: str,
    new_attachments: list[str] | None = None,
    new_msg: discord.Message | None = None,
    is_group: bool = False,
    extra_queue: Any = None,
) -> bool:
    """Coalesce a rapid split-delivery or sequential message from the same author
    into an already queued turn before execution begins.
    Returns True if successfully coalesced into an existing queued turn, False otherwise.
    """
    try:
        cid = int(channel_id) if str(channel_id).isdigit() else channel_id
        aid = int(author_id) if author_id is not None and str(author_id).isdigit() else author_id

        queues_to_check = []
        ch_q = channel_queues.get(cid)
        if ch_q is not None and hasattr(ch_q, "_queue"):
            queues_to_check.append(ch_q._queue)

        if extra_queue is not None:
            if hasattr(extra_queue, "queue") and hasattr(extra_queue.queue, "_queue"):
                queues_to_check.append(extra_queue.queue._queue)
            elif hasattr(extra_queue, "_queue"):
                queues_to_check.append(extra_queue._queue)

        waiting_item = channel_waiting_items.get(cid)
        if waiting_item is None and isinstance(cid, int):
            waiting_item = channel_waiting_items.get(str(cid))
        if waiting_item is not None:
            queues_to_check.append([waiting_item])

        for q_deque in queues_to_check:
            for item in reversed(q_deque):
                if not isinstance(item, dict):
                    continue
                item_cid = item.get("channel_id")
                item_aid = item.get("author_id")
                item_aname = item.get("author_name")

                # Match channel and author
                if item_cid == cid and (
                    (aid is not None and item_aid is not None and item_aid == aid)
                    or (author_name and item_aname and item_aname == author_name)
                ):
                    # Coalesce into this queued item!
                    if item.get("is_steer"):
                        prev_raw = item.get("raw_prompt") or item.get("prompt", "")
                        combined_raw = f"{prev_raw}\n\n{new_text}".strip()
                        item["raw_prompt"] = combined_raw
                        item["prompt"] = format_steering_prompt(
                            new_directive=combined_raw,
                            original_task=item.get("original_task"),
                            author_name=author_name,
                            is_group=is_group,
                        )
                    else:
                        item["prompt"] = f"{item['prompt']}\n\n{new_text}".strip()
                        if "raw_prompt" in item:
                            item["raw_prompt"] = f"{item['raw_prompt']}\n\n{new_text}".strip()

                    if new_attachments:
                        item.setdefault("attachments", []).extend(new_attachments)

                    if new_msg:
                        item["reply_target"] = new_msg

                    item["coalesced_count"] = item.get("coalesced_count", 1) + 1
                    item["updated_at"] = time.perf_counter()
                    print(
                        f"[Bridge] 🧩 Coalesced rapid message from {author_name} (ID: {aid}) "
                        f"into pending turn for channel {cid} (total parts: {item['coalesced_count']})"
                    )
                    return True
    except Exception as ce:
        print(f"[Bridge] Warning during pending turn coalescing: {ce}")

    return False



async def apply_bot_presence(bot: discord.Client, custom_activity: str = None, status_override: str = None):
    """Update Discord bot rich presence and custom activity string."""
    try:
        if not bot or not bot.is_ready():
            return
        if custom_activity is None:
            from tools.bridge_engine import format_active_presence_text
            active_text = format_active_presence_text()
            if active_text:
                custom_activity = active_text
                status_override = status_override or "dnd"
        if custom_activity is not None:
            activity = discord.CustomActivity(name=custom_activity[:128])
            st = discord.Status.dnd if status_override == "dnd" else (
                discord.Status.idle if status_override == "idle" else discord.Status.online
            )
            await bot.change_presence(activity=activity, status=st)
            return

        from tools.bridge_state import get_active_agent_role
        from tools.set_status import get_status
        data = get_status()
        role = get_active_agent_role()
        default_name = "Vulcan" if role == "vulcan" else ("Ivy" if role == "ivy" else "Zero")
        default_act = f"{default_name} is online and ready."
        act_text = data.get("activity_text", default_act)[:128]
        if role != "zero" and not data.get("is_custom") and act_text == "Zero is online and ready.":
            act_text = default_act
        act_type = str(data.get("activity_type", "custom")).lower()
        st_str = str(data.get("status", "online")).lower()

        st_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible
        }
        st = st_map.get(st_str, discord.Status.online)

        if act_type == "playing":
            activity = discord.Game(name=act_text)
        elif act_type == "watching":
            activity = discord.Activity(type=discord.ActivityType.watching, name=act_text)
        elif act_type == "listening":
            activity = discord.Activity(type=discord.ActivityType.listening, name=act_text)
        elif act_type == "competing":
            activity = discord.Activity(type=discord.ActivityType.competing, name=act_text)
        else:
            activity = discord.CustomActivity(name=act_text)

        await bot.change_presence(activity=activity, status=st)
    except Exception as e:
        print(f"[Bridge] Error setting bot presence: {e}")




def is_bridge_busy(home_queue=None, ext_queue=None, exclude_channel_id: int | None = None) -> list[str]:
    """Check if any task is actively running or queued across home and external channels."""
    try:
        reap_stale_in_flight_entries()
    except Exception:
        pass
    home_proc_busy = br.active_proc is not None and br.active_proc.returncode is None
    home_queue_busy = home_queue is not None and not home_queue.empty()
    ext_busy = (br.ext_active_proc is not None and br.ext_active_proc.returncode is None) or (ext_queue is not None and not ext_queue.empty())
    role = get_active_agent_role()
    primary_ch_label = "#forge" if role == "vulcan" else ("#baseball" if role == "ivy" else "#zero-chat")
    primary_cid = get_primary_channel_id()
    busy = []
    if (home_proc_busy and (exclude_channel_id is None or str(exclude_channel_id) != str(primary_cid))) or home_queue_busy:
        busy.append(primary_ch_label)
    if ext_busy:
        busy.append("Crab Cavern")
    for cid, t in list(channel_active_tasks.items()):
        if exclude_channel_id is not None and str(cid) == str(exclude_channel_id):
            continue
        if t and not t.done():
            ch_name = primary_ch_label if str(cid) == str(primary_cid) else f"channel:{cid}"
            if ch_name not in busy:
                busy.append(ch_name)
    for tid, t in list(thread_active_tasks.items()):
        if exclude_channel_id is not None and str(tid) == str(exclude_channel_id):
            continue
        if t and not t.done():
            th_name = f"thread:{tid}"
            if th_name not in busy:
                busy.append(th_name)
    for cid, proc in list(br.channel_active_procs.items()):
        if exclude_channel_id is not None and str(cid) == str(exclude_channel_id):
            continue
        if proc is not None and getattr(proc, "returncode", None) is None:
            ch_name = primary_ch_label if str(cid) == str(primary_cid) else f"channel:{cid}"
            if ch_name not in busy:
                busy.append(ch_name)
    for cid, q in list(channel_queues.items()):
        if exclude_channel_id is not None and str(cid) == str(exclude_channel_id) and q.empty():
            continue
        if not q.empty():
            ch_name = primary_ch_label if str(cid) == str(primary_cid) else f"channel:{cid}"
            if ch_name not in busy:
                busy.append(ch_name)
    if not is_ivy_agent() and role != "ivy":
        try:
            from tools.forge import has_active_forge_builds
            for b_label in has_active_forge_builds():
                busy.append(f"#forge:{b_label}")
        except Exception:
            pass
    if role == "zero" and not is_vulcan_agent() and not is_ivy_agent():
        try:
            import tools.bridge_voice as _bv

            voice_mgr = getattr(_bv, "_voice_manager", None)
            if voice_mgr is not None and getattr(voice_mgr, "is_active", False):
                busy.append("#zero-voice")
        except Exception:
            pass
    return busy


def resolve_typing_target(target: Any) -> Any:
    """Resolve the typing destination channel from a Message, Thread, Channel, mock, or callable."""
    if callable(target) and not hasattr(target, "channel") and not hasattr(target, "reply") and not hasattr(target, "send"):
        try:
            target = target()
        except Exception:
            return None
    if target is None:
        return None
    if hasattr(target, "channel") and target.channel is not None and hasattr(target.channel, "typing"):
        return target.channel
    if hasattr(target, "typing"):
        return target
    if hasattr(target, "channel") and target.channel is not None:
        return target.channel
    return target


async def _send_one_typing(dest: Any) -> None:
    """Send a single typing heartbeat to a channel destination, supporting discord.py objects and mocks."""
    if dest is None:
        return
    if hasattr(dest, "typing"):
        t = dest.typing()
        if hasattr(t, "wrapped_typer"):
            await t.wrapped_typer()
        elif hasattr(t, "__aenter__"):
            await t.__aenter__()
            if hasattr(t, "__aexit__"):
                await t.__aexit__(None, None, None)
        elif asyncio.iscoroutine(t) or hasattr(t, "__await__"):
            await t


@contextlib.asynccontextmanager
async def resilient_typing(target: Any, interval: float = 6.0):
    """Resilient typing indicator context manager.
    
    Continuously sends Discord typing heartbeats every `interval` seconds across
    long-running turns. Catches transient network errors, socket timeouts, and rate
    limits without dying silently, and cleanly cancels when the turn completes.
    """
    dest = resolve_typing_target(target)
    if dest is None or not hasattr(dest, "typing"):
        yield
        return

    stop_event = asyncio.Event()

    async def _typing_loop():
        # First heartbeat immediately
        try:
            await _send_one_typing(dest)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                curr_dest = resolve_typing_target(target) if callable(target) else dest
                try:
                    await _send_one_typing(curr_dest)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

    task = asyncio.create_task(_typing_loop())
    await asyncio.sleep(0)
    try:
        yield
    finally:
        stop_event.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass


async def run_thread_turn_worker(item, bot: discord.Client, presence_fn=None, button_choice_fn=None, quick_choice_view_cls=QuickChoiceView):
    """Concurrent worker executing tasks inside dedicated Discord Threads."""
    prompt = item["prompt"]
    status_msg = item["status_msg"]
    reply_target = item["reply_target"]
    attachments = item["attachments"]
    channel_id = item.get("channel_id", TARGET_CHANNEL_ID)
    rules = get_runtime_rules()
    ticker_enabled = rules.get("live_status_ticker_enabled", False)
    if ticker_enabled and not status_msg and reply_target:
        try:
            if hasattr(reply_target, "reply"):
                status_msg = await reply_target.reply("⏳ *Processing task...*")
            elif hasattr(reply_target, "send"):
                status_msg = await reply_target.send("⏳ *Processing task...*")
        except Exception:
            pass
    try:
        kwargs = {
            "mode": "home",
            "channel_id": channel_id,
            "apply_presence_fn": presence_fn,
            "button_choice_fn": button_choice_fn,
            "quick_choice_view_cls": quick_choice_view_cls,
            "queued_at": item.get("queued_at"),
        }
        if item.get("model_override"):
            kwargs["model_override"] = item["model_override"]
        sem = get_concurrency_semaphore()
        async with resilient_typing(lambda: item.get("reply_target") or reply_target):
            async with sem:
                exec_prompt = item.get("prompt", prompt)
                exec_reply_target = item.get("reply_target") or reply_target
                exec_attachments = item.get("attachments", attachments)
                await execute_agy_turn(exec_prompt, status_msg, exec_reply_target, exec_attachments, **kwargs)
    except Exception as e:
        print(f"[Thread Worker] Error in thread turn execution: {e}")
        try:
            if hasattr(reply_target, "send"):
                await reply_target.send(f"⚠️ **Error in thread execution:** {e}")
            elif hasattr(reply_target, "reply"):
                await reply_target.reply(f"⚠️ **Error in thread execution:** {e}")
        except Exception:
            pass
    finally:
        tid = getattr(getattr(reply_target, "channel", None), "id", None) or getattr(reply_target, "id", None) or channel_id
        if tid in thread_active_tasks:
            del thread_active_tasks[tid]


async def run_channel_turn_worker(
    channel_id: int,
    ch_queue: asyncio.Queue,
    bot: discord.Client,
    presence_fn=None,
    button_choice_fn=None,
    quick_choice_view_cls=QuickChoiceView,
    reload_fn=None,
    home_queue=None,
    ext_queue=None,
):
    """Dedicated worker processing turns for a specific channel sequentially."""
    global active_turn_task, active_status_msg
    is_home_root = channel_id in (TARGET_CHANNEL_ID, get_primary_channel_id())
    sem = get_concurrency_semaphore()

    try:
        while not ch_queue.empty():
            try:
                item = ch_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            prompt = item["prompt"]
            status_msg = item.get("status_msg")
            reply_target = item.get("reply_target")

            turn_mode = item.get("mode", "home" if is_home_root else "external")
            author_name = item.get("author_name", "")

            # If live_status_ticker_enabled is False, do not spawn synthetic placeholder messages in home channels.
            # Secondary home channels remain silent with native typing indicators, exactly like #zero-chat.
            rules = get_runtime_rules()
            ticker_enabled = rules.get("live_status_ticker_enabled", False)
            if ticker_enabled and not status_msg and reply_target and not is_home_root and turn_mode == "home":
                try:
                    if hasattr(reply_target, "reply"):
                        status_msg = await reply_target.reply("⏳ *Processing task...*")
                    elif hasattr(reply_target, "send"):
                        status_msg = await reply_target.send("⏳ *Processing task...*")
                except Exception as se:
                    print(f"[Channel Worker {channel_id}] Notice creating status placeholder: {se}")

            channel_active_tasks[channel_id] = asyncio.current_task()
            channel_active_prompts[channel_id] = prompt
            if is_home_root:
                active_turn_task = asyncio.current_task()
                active_status_msg = status_msg
            if status_msg:
                channel_active_status_msgs[channel_id] = status_msg

            try:
                async def _exec():
                    channel_waiting_items.pop(channel_id, None)
                    prompt = item["prompt"]
                    reply_target = item.get("reply_target")
                    attachments = item.get("attachments", [])
                    channel_active_prompts[channel_id] = prompt
                    kwargs = {
                        "mode": turn_mode,
                        "channel_id": channel_id,
                        "author_name": author_name,
                        "apply_presence_fn": presence_fn,
                        "button_choice_fn": button_choice_fn,
                        "quick_choice_view_cls": quick_choice_view_cls,
                        "is_last_word": item.get("is_last_word", False),
                        "last_word_bot_id": item.get("last_word_bot_id"),
                        "last_word_bot_name": item.get("last_word_bot_name"),
                        "last_word_streak": item.get("last_word_streak", 0),
                        "queued_at": item.get("queued_at"),
                        "is_physical_mention": item.get("is_physical_mention", False),
                        "is_ambient_chime_in": item.get("is_ambient_chime_in", False),
                    }
                    if item.get("model_override"):
                        kwargs["model_override"] = item["model_override"]
                    await execute_agy_turn(prompt, status_msg, reply_target, attachments, **kwargs)

                # Priority Fast-Lane: Dedicated persistent channels (#zero-chat, #the-banana-stand, #lounge)
                # and interactive channels (#gotchi, #gotchi-chat, #zero-ops) run immediately without semaphore gating.
                # Secondary background channels acquire semaphore with typing heartbeats active while waiting.
                async with resilient_typing(lambda: item.get("reply_target") or reply_target):
                    if is_fast_lane_channel(channel_id):
                        await _exec()
                    else:
                        channel_waiting_items[channel_id] = item
                        try:
                            async with sem:
                                await _exec()
                        finally:
                            channel_waiting_items.pop(channel_id, None)

            except Exception as e:
                print(f"[Channel Worker {channel_id}] Error in turn execution: {e}")
                if not is_excluded_channel(channel_id):
                    try:
                        err_target = item.get("reply_target") or reply_target
                        if hasattr(err_target, "reply"):
                            await err_target.reply(f"⚠️ **Error executing task:** {e}")
                        elif hasattr(err_target, "send"):
                            await err_target.send(f"⚠️ **Error executing task:** {e}")
                    except Exception:
                        try:
                            target_ch = getattr(err_target, "channel", err_target)
                            if hasattr(target_ch, "send"):
                                await target_ch.send(f"⚠️ **Error executing task:** {e}")
                        except Exception:
                            pass
            finally:
                channel_waiting_items.pop(channel_id, None)
                channel_active_tasks.pop(channel_id, None)
                channel_active_prompts.pop(channel_id, None)
                if is_home_root:
                    active_turn_task = None
                    active_status_msg = None
                channel_active_status_msgs.pop(channel_id, None)
                ch_queue.task_done()

            # Immediate post-turn check for reload flag or monotonic reload ledger (defer if busy)
            reload_flag = DATA_DIR / "reload_bridge.flag"
            active_role = get_active_agent_role()
            try:
                pending_req = get_pending_reload_request(active_role, data_dir=DATA_DIR)
            except Exception:
                pending_req = None
            if reload_flag.exists() or pending_req:
                other_busy = is_bridge_busy(
                    home_queue=home_queue,
                    ext_queue=ext_queue,
                    exclude_channel_id=channel_id,
                )
                if other_busy:
                    print(
                        f"[Channel Worker {channel_id}] Post-turn reload pending, "
                        f"but bridge channels are busy ({other_busy}). Deferring reload."
                    )
                elif reload_flag.exists():
                    try:
                        reload_flag.unlink()
                    except Exception:
                        pass
                    if pending_req and pending_req.get("request_id"):
                        try:
                            mark_reload_request_applied(
                                active_role,
                                pending_req["request_id"],
                                auto=False,
                                data_dir=DATA_DIR,
                            )
                        except Exception:
                            pass
                    print(f"[Channel Worker {channel_id}] Post-turn reload flag detected (all channels idle). Executing in-place reload...")
                    if reload_fn:
                        await reload_fn(None, initiator="agent", force=True, reason="Post-turn in-place reload flag")
                    else:
                        await execute_bridge_reload(bot, None, initiator="agent", force=True, reason="Post-turn in-place reload flag")
                elif pending_req:
                    req_id = pending_req["request_id"]
                    req_reason = pending_req.get("reason") or "Post-turn ledger auto-reload"
                    mark_reload_request_applied(active_role, req_id, auto=True, data_dir=DATA_DIR)
                    print(
                        f"[Channel Worker {channel_id}] Post-turn reload request {req_id} "
                        f"detected (all channels idle). Executing in-place reload..."
                    )
                    if reload_fn:
                        await reload_fn(None, initiator="auto-reload", force=True, reason=req_reason, announce=False)
                    else:
                        await execute_bridge_reload(bot, None, initiator="auto-reload", force=True, reason=req_reason, announce=False)

    finally:
        channel_worker_tasks.pop(channel_id, None)
        channel_active_tasks.pop(channel_id, None)
        if thread_active_tasks.get(channel_id) is asyncio.current_task():
            thread_active_tasks.pop(channel_id, None)


async def queue_worker(
    home_turn_queue,
    bot: discord.Client,
    presence_fn=None,
    button_choice_fn=None,
    quick_choice_view_cls=QuickChoiceView,
    reload_fn=None,
    ext_turn_queue=None,
):
    """Central home dispatcher routing turns to parallel per-channel/per-thread FIFO workers."""
    try:
        while True:
            item = await home_turn_queue.get()
            reply_target = item.get("reply_target")
            channel_id = item.get("channel_id", TARGET_CHANNEL_ID)
            is_thread_task = item.get("is_thread_task", False) or (
                reply_target is not None
                and (
                    isinstance(reply_target, discord.Thread)
                    or isinstance(getattr(reply_target, "channel", None), discord.Thread)
                )
            )

            if is_thread_task:
                if isinstance(reply_target, discord.Thread):
                    tid_raw = reply_target.id
                else:
                    ch_id_attr = getattr(getattr(reply_target, "channel", None), "id", None)
                    rt_id_attr = getattr(reply_target, "id", None)
                    if isinstance(ch_id_attr, (int, str)) and str(ch_id_attr).isdigit():
                        tid_raw = ch_id_attr
                    elif isinstance(rt_id_attr, (int, str)) and str(rt_id_attr).isdigit():
                        tid_raw = rt_id_attr
                    else:
                        tid_raw = channel_id
                cid = int(tid_raw) if str(tid_raw).isdigit() else tid_raw
                item.setdefault("mode", "home")
                item["channel_id"] = cid
                item["is_thread_task"] = True
            else:
                cid = int(channel_id) if str(channel_id).isdigit() else channel_id

            q = get_channel_queue(cid)
            await q.put(item)
            home_turn_queue.task_done()

            existing_task = channel_worker_tasks.get(cid)
            if existing_task is None or existing_task.done():
                t = asyncio.create_task(
                    run_channel_turn_worker(
                        cid,
                        q,
                        bot,
                        presence_fn,
                        button_choice_fn,
                        quick_choice_view_cls,
                        reload_fn,
                        home_queue=home_turn_queue,
                        ext_queue=ext_turn_queue,
                    )
                )
                channel_worker_tasks[cid] = t
                if is_thread_task:
                    thread_active_tasks[cid] = t
    finally:
        for cid, t in list(channel_worker_tasks.items()):
            if t and not t.done():
                t.cancel()


async def external_queue_worker(
    ext_turn_queue,
    bot: discord.Client,
    presence_fn=None,
    button_choice_fn=None,
    quick_choice_view_cls=QuickChoiceView,
    reload_fn=None,
    home_turn_queue=None,
):
    """External dispatcher routing turns to parallel per-channel workers."""
    while True:
        item = await ext_turn_queue.get()
        channel_id = item.get("channel_id", 0)
        cid = int(channel_id) if str(channel_id).isdigit() else channel_id
        q = get_channel_queue(cid)
        await q.put(item)
        ext_turn_queue.task_done(item)

        existing_task = channel_worker_tasks.get(cid)
        if existing_task is None or existing_task.done():
            t = asyncio.create_task(
                run_channel_turn_worker(
                    cid,
                    q,
                    bot,
                    presence_fn,
                    button_choice_fn,
                    quick_choice_view_cls,
                    reload_fn,
                    home_queue=home_turn_queue,
                    ext_queue=ext_turn_queue,
                )
            )
            channel_worker_tasks[cid] = t


def _warm_fastembed_sync() -> bool:
    """Synchronously load and run a warmup embedding pass on the shared FastEmbed ONNX model."""
    from tools.transcript_index import get_embedding_model

    model = get_embedding_model()
    if model is None:
        return False
    list(model.embed(["warmup"]))
    return True


async def warmup_fastembed_embedder(force: bool = False) -> bool:
    """Pre-warm FastEmbed ONNX runtime and BAAI/bge-small-en-v1.5 off the event loop at boot."""
    if not force and os.getenv("TESTING") == "1":
        return False
    t0 = time.perf_counter()
    try:
        ok = await asyncio.to_thread(_warm_fastembed_sync)
        if ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            print(f"[Antigravity] FastEmbed ONNX embedder pre-warmed in {elapsed_ms:.0f}ms.")
        return bool(ok)
    except Exception as e:
        print(f"[Bridge] Warning warming FastEmbed embedder: {e}")
        return False


async def recover_in_flight_turns_on_ready(bot: Any) -> tuple[str | None, int]:
    """Recover stranded status and checklist messages from IN_FLIGHT_FILE on startup."""
    interrupted_prompt: str | None = None
    interrupted_attempts = 1
    if not IN_FLIGHT_FILE.exists():
        return interrupted_prompt, interrupted_attempts

    try:
        with open(IN_FLIGHT_FILE) as f:
            info = json.load(f)
        if isinstance(info, dict):
            channel_entries = [
                v
                for v in info.values()
                if isinstance(v, dict)
                and any(
                    k in v
                    for k in ("channel_id", "prompt", "status_msg_id", "checklist_msg_id")
                )
            ]
            if not channel_entries and any(
                k in info
                for k in ("channel_id", "prompt", "status_msg_id", "checklist_msg_id")
            ):
                channel_entries = [info]

            interrupted_prompt = info.get("prompt")
            interrupted_attempts = info.get("attempts", 1)
            if not interrupted_prompt and channel_entries:
                latest_entry = max(
                    channel_entries, key=lambda e: float(e.get("ts") or 0.0)
                )
                interrupted_prompt = latest_entry.get("prompt")
                interrupted_attempts = latest_entry.get("attempts", 1)

            bot_avatar = getattr(
                getattr(getattr(bot, "user", None), "display_avatar", None),
                "url",
                None,
            )
            if not isinstance(bot_avatar, str) or not bot_avatar.startswith(
                ("https://", "http://")
            ):
                bot_avatar = None

            for entry in channel_entries:
                ch_id = entry.get("channel_id") or TARGET_CHANNEL_ID
                if str(ch_id).isdigit():
                    ch_id = int(ch_id)
                msg_id = entry.get("status_msg_id")
                checklist_msg_id = entry.get("checklist_msg_id")
                entry_attempts = entry.get("attempts", 1)
                entry_title = (
                    entry.get("checklist_title")
                    or entry.get("prompt")
                    or "Active Task"
                )
                try:
                    ch = bot.get_channel(ch_id) or await bot.fetch_channel(ch_id)
                except Exception:
                    ch = None
                if ch:
                    if msg_id:
                        try:
                            msg = await ch.fetch_message(msg_id)
                            if msg:
                                if entry_attempts >= 2:
                                    await msg.edit(
                                        content="⚠️ *Turn timed out or was interrupted repeatedly and was cleared from queue to prevent an execution loop. Ready.*"
                                    )
                                else:
                                    await msg.edit(
                                        content="⚠️ *Turn was interrupted by a system restart. Recovered and ready.*"
                                    )
                        except Exception:
                            pass
                    if checklist_msg_id:
                        try:
                            c_msg = await ch.fetch_message(checklist_msg_id)
                            if c_msg:
                                interrupted_reason = (
                                    "Interrupted repeatedly — cleared from queue"
                                    if entry_attempts >= 2
                                    else "Interrupted by restart"
                                )
                                interrupted_view = build_interrupted_checklist_view(
                                    title=str(entry_title),
                                    reason=interrupted_reason,
                                    avatar_url=bot_avatar,
                                )
                                await c_msg.edit(view=interrupted_view)
                        except Exception:
                            pass
        IN_FLIGHT_FILE.unlink()
    except Exception as e:
        print(f"[Bridge] In-flight recovery error: {e}")
        try:
            IN_FLIGHT_FILE.unlink()
        except Exception:
            pass
    return interrupted_prompt, interrupted_attempts


def _should_suppress_startup_checkin(restart_initiator: str, interrupted_prompt: str | None) -> bool:
    """Return True when a clean auto-reload should skip posting the startup online check-in."""
    return (
        str(restart_initiator or "").strip().lower() == "auto-reload"
        and not str(interrupted_prompt or "").strip()
    )


async def handle_on_ready(
    bot: discord.Client,
    turn_queue,
    ext_turn_queue,
    start_workers_fn,
    start_scheduler_fn,
    presence_fn=None,
    reload_fn=None,
):
    """Handle bot startup, presence restoration, credential syncing, and reboot briefings."""
    global has_notified_ready, _fastembed_warmup_task
    sync_credentials()
    update_beacon("IDLE", "")
    if presence_fn:
        await presence_fn()
    print(f"[Antigravity] Logged in as {bot.user} (ID: {bot.user.id})")

    if start_workers_fn:
        try:
            start_workers_fn()
        except Exception as swe:
            print(f"[Bridge] Warning starting workers in handle_on_ready: {swe}")

    if start_scheduler_fn:
        try:
            await start_scheduler_fn()
        except Exception as sse:
            print(f"[Bridge] Warning starting scheduler in handle_on_ready: {sse}")

    # Ensure Persistent MCP Daemon, Inbound Email Listener, Amazon Order Listener, Health Server, and Banana Watcher (non-Ivy)
    if not is_ivy_agent():
        # Ensure Persistent MCP Daemon is active
        try:
            from tools.mcp_daemon import ensure_mcp_daemon_running, get_status
            await asyncio.to_thread(ensure_mcp_daemon_running)
            mcp_status = await asyncio.to_thread(get_status)
            print(f"[Antigravity] Persistent MCP Daemon active (PID: {mcp_status.get('pid')}, healthy: {mcp_status.get('healthy')}).")
        except Exception as me:
            print(f"[Bridge] Warning initializing MCP daemon: {me}")

        try:
            from tools.zero_mail_listener import ensure_mail_listener_running, get_status as get_mail_status
            await asyncio.to_thread(ensure_mail_listener_running)
            mail_status = await asyncio.to_thread(get_mail_status)
            print(f"[Antigravity] Inbound Email Listener active (PID: {mail_status.get('pid')}, target: {mail_status.get('target')}).")
        except Exception as mle:
            print(f"[Bridge] Warning initializing email listener: {mle}")

        # Ensure Amazon Order Listener Daemon is active
        try:
            from tools.amazon_order_listener import ensure_amazon_listener_running, get_status as get_amazon_status
            await asyncio.to_thread(ensure_amazon_listener_running)
            amazon_status = await asyncio.to_thread(get_amazon_status)
            print(f"[Antigravity] Amazon Order Listener active (PID: {amazon_status.get('pid')}).")
        except Exception as aoe:
            print(f"[Bridge] Warning initializing Amazon order listener: {aoe}")

        # Ensure Zero Health Check HTTP Server is active (for zero.brock.ventures)
        try:
            from tools.zero_health_server import ensure_health_server_running, get_status as get_health_status
            await asyncio.to_thread(ensure_health_server_running)
            health_status = await asyncio.to_thread(get_health_status)
            print(f"[Antigravity] Zero Health Server active (PID: {health_status.get('pid')}, port: {health_status.get('port')}).")
        except Exception as hse:
            print(f"[Bridge] Warning initializing health server: {hse}")

        # Ensure Banana Watcher Daemon is running in #the-banana-stand
        try:
            from tools.banana_watcher import ensure_banana_watcher_running, get_daemon_status as get_bw_status
            await asyncio.to_thread(ensure_banana_watcher_running)
            bw_status = await asyncio.to_thread(get_bw_status)
            print(f"[Antigravity] Banana Watcher active (PID: {bw_status.get('pid')}).")
        except Exception as bwe:
            print(f"[Bridge] Warning initializing Banana Watcher: {bwe}")

    # Ensure BRIEF Daemon is running (Zero only; never Vulcan or Ivy)
    if get_active_agent_role() == "zero":
        try:
            brief_config_path = Path("/workspace/memory/private/brief/config.toml")
            if brief_config_path.exists():
                from tools.brief.config import BriefConfig, is_kill_switch_active
                from tools.brief.daemon import ensure_brief_daemon_running, get_daemon_pid

                brief_cfg = BriefConfig.load(
                    config_path=brief_config_path,
                    state_dir="/workspace/data/brief",
                    memory_dir="/workspace/memory/private/brief",
                )
                if is_kill_switch_active(brief_cfg.kill_switch_path):
                    print("[Antigravity] BRIEF daemon paused via kill_switch.flag; skipping boot auto-start.")
                elif brief_cfg.runtime_mode == "reader":
                    print("[Antigravity] BRIEF configured in external reader mode; skipping local daemon auto-start.")
                elif brief_cfg.runtime_mode == "gate":
                    started = await asyncio.to_thread(ensure_brief_daemon_running, brief_cfg, mode="gate")
                    brief_pid = await asyncio.to_thread(get_daemon_pid, brief_cfg, mode="gate")
                    print(f"[Antigravity] BRIEF gate daemon active (started={started}, PID: {brief_pid}).")
                else:
                    started = await asyncio.to_thread(ensure_brief_daemon_running, brief_cfg)
                    brief_pid = await asyncio.to_thread(get_daemon_pid, brief_cfg)
                    print(f"[Antigravity] BRIEF daemon active (started={started}, PID: {brief_pid}).")
        except Exception as bde:
            print(f"[Bridge] Warning initializing BRIEF daemon: {bde}")

    # Reconcile FORGE worktrees and interrupted chunks on boot (Zero/Vulcan only)
    if not is_ivy_agent():
        try:
            from tools.forge import reconcile_forge_on_boot
            forge_rec = await asyncio.to_thread(reconcile_forge_on_boot)
            print(f"[Antigravity] FORGE boot reconciliation complete: {forge_rec}")
        except Exception as fre:
            print(f"[Bridge] Warning during FORGE boot reconciliation: {fre}")

    # Ensure Dedicated Persistent Channel Daemons are warmed up (#zero-chat, #the-banana-stand, #lounge)
    try:
        from tools.bridge_daemons import warmup_persistent_daemons
        print("[Antigravity] Warming up dedicated persistent daemons...")
        await warmup_persistent_daemons()
        print("[Antigravity] Dedicated persistent daemons warmed up.")
    except Exception as dme:
        print(f"[Bridge] Warning initializing persistent daemons: {dme}")

    # Pre-warm FastEmbed ONNX embedder in background without blocking bot readiness
    try:
        should_warm_fastembed = (
            _fastembed_warmup_task is None
            or (
                _fastembed_warmup_task.done()
                and (
                    _fastembed_warmup_task.cancelled()
                    or _fastembed_warmup_task.exception() is not None
                    or not _fastembed_warmup_task.result()
                )
            )
        )
        if should_warm_fastembed:
            _fastembed_warmup_task = asyncio.create_task(warmup_fastembed_embedder())
    except Exception as fwe:
        print(f"[Bridge] Warning scheduling FastEmbed warmup: {fwe}")

    # Clean up any zombie in-flight turn from an interrupted restart
    interrupted_prompt, interrupted_attempts = await recover_in_flight_turns_on_ready(bot)

    # Check for pending external auth state across restart (e.g. Nintendo Switch nxapi)
    try:
        pending_auth_files = list(DATA_DIR.glob("*_pending_auth.json"))
        for p_file in pending_auth_files:
            try:
                mtime = p_file.stat().st_mtime
                if (time.time() - mtime) < 1800:
                    service_name = p_file.stem.replace("_pending_auth", "").upper()
                    print(f"[Bridge] 🔑 Detected active {service_name} pending auth from before restart ({p_file.name}). State preserved.")
            except Exception:
                pass
    except Exception as pae:
        print(f"[Bridge] Warning scanning pending auth files: {pae}")

    active_role = get_active_agent_role()
    primary_ch_id = get_primary_channel_id()

    # On initial boot, load persisted turns; on gateway reconnect, preserve active in-memory queue
    if not has_notified_ready:
        for q_obj, default_mode in ((turn_queue, "home"), (ext_turn_queue, "external")):
            if q_obj is not None and hasattr(q_obj, "load_persisted"):
                try:
                    res = q_obj.load_persisted()
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, list):
                        for item in res:
                            if isinstance(item, dict) and item.get("prompt"):
                                q_ts = item.get("queued_at_epoch") or item.get("queued_at", 0)
                                if isinstance(q_ts, (int, float)) and (time.time() - q_ts) < 900:
                                    if not item.get("reply_target"):
                                        raw_cid = item.get("channel_id")
                                        if raw_cid is None and default_mode == "home":
                                            raw_cid = primary_ch_id
                                        if raw_cid is None:
                                            print("[Bridge] Skipping persisted external turn — missing channel_id.")
                                            continue
                                        cid = int(raw_cid) if str(raw_cid).isdigit() else raw_cid
                                        target_ch = None
                                        try:
                                            target_ch = bot.get_channel(cid)
                                            if target_ch is None and hasattr(bot, "fetch_channel"):
                                                target_ch = await bot.fetch_channel(cid)
                                        except Exception as fce:
                                            print(f"[Bridge] Skipping persisted turn — failed fetching channel {cid}: {fce}")
                                            target_ch = None
                                        if target_ch is None:
                                            print(f"[Bridge] Skipping persisted turn — channel {cid} unavailable.")
                                            continue
                                        item["reply_target"] = target_ch
                                        item["channel_id"] = cid
                                    item.setdefault("status_msg", None)
                                    item.setdefault("attachments", [])
                                    if not item.get("mode"):
                                        item["mode"] = default_mode
                                    item["queued_at"] = time.perf_counter()
                                    await q_obj.put(item)
                except Exception as pe:
                    print(f"[Bridge] Error loading persisted turn queue: {pe}")

    if not has_notified_ready:
        has_notified_ready = True
        ch = bot.get_channel(primary_ch_id)
        
        # Check restart context
        restart_reason = "System startup / container boot"
        restart_initiator = ""
        is_intentional = False
        is_oom_crash = False
        if RESTART_INTENT_FILE.exists():
            try:
                with open(RESTART_INTENT_FILE) as f:
                    r_data = json.load(f)
                if isinstance(r_data, dict):
                    restart_reason = r_data.get("reason", restart_reason)
                    restart_initiator = str(r_data.get("initiator") or "").strip().lower()
                    is_intentional = True
                RESTART_INTENT_FILE.unlink()
            except Exception:
                pass
        else:
            try:
                oom_reason = await asyncio.to_thread(detect_recent_container_oom)
                if oom_reason:
                    restart_reason = oom_reason
                    is_oom_crash = True
            except Exception:
                pass

        if _should_suppress_startup_checkin(restart_initiator, interrupted_prompt):
            print(f"[Bridge] Suppressing startup online check-in after clean auto-reload (reason={restart_reason})")
        else:
            default_agent_name = "Vulcan" if active_role == "vulcan" else ("Ivy" if active_role == "ivy" else "Zero")
            agent_name = os.environ.get("AGENT_NAME", default_agent_name).strip() or default_agent_name
            target_ch_name = "#forge" if active_role == "vulcan" else ("#baseball" if active_role == "ivy" else "#zero-chat")

            host_name = os.environ.get("NAS_HOST_2_NAME", "Host2")
            reason_tag = (
                "(Planned Feature Deploy/Update)"
                if is_intentional
                else ("(Unplanned Container OOM Restart)" if is_oom_crash else "(System/Container Boot)")
            )
            startup_prompt = (
                "[SYSTEM REBOOT & STARTUP EVENT]\n"
                f"You ({agent_name}) just completed a reboot/reload on {host_name}.\n"
                f"• Restart Reason: {restart_reason} {reason_tag}\n"
            )

            if interrupted_prompt:
                if interrupted_attempts >= 2:
                    startup_prompt += f"• Interrupted Task Prior to Reboot: \"{interrupted_prompt[:150]}\" (cleared after {interrupted_attempts} attempts to prevent hang loop)\n"
                else:
                    startup_prompt += f"• Interrupted Task Prior to Reboot: \"{interrupted_prompt[:150]}\"\n"

            startup_prompt += (
                f"\nDeliver a brief, direct restart check-in to Ryan in {target_ch_name} (1–2 sentences max):\n"
                "1. MUST start your message with the exact standard status header:\n"
                f"🟢 **{agent_name} is online and ready.**\n\n"
                "2. State concisely why you restarted in plain language (do NOT mention git commit hashes, test counts, or internal sync details).\n"
                "3. Do NOT invent filler next-step menus or artificial [CHOICES: ...] buttons, and NEVER prompt Ryan to merge, commit, or run routine git housekeeping (land any autonomous git cleanup silently before replying). Only include [CHOICES: ...] if an interrupted user task or genuine architectural decision actively requires Ryan\x27s approval."
            )

            if ch:
                try:
                    await turn_queue.put({
                        "prompt": startup_prompt,
                        "status_msg": None,
                        "reply_target": ch,
                        "attachments": [],
                        "is_steer": False,
                        "mode": "home",
                        "channel_id": primary_ch_id,
                        "queued_at": time.perf_counter(),
                    })
                    print("[Bridge] Successfully queued agentic reboot briefing turn.")
                except Exception as e:
                    print(f"[Bridge] Failed to queue startup briefing: {e}")

    # Warm channel history for active sessions and all home domain channels so Zero starts with recent context
    channels_to_warm = set()
    if SESSIONS_FILE.exists():
        try:
            with open(SESSIONS_FILE) as f:
                s_map = json.load(f)
            for ch_key in s_map:
                if ch_key != "home" and str(ch_key).isdigit():
                    cid_val = int(ch_key)
                    if active_role == "zero" or is_home_channel(cid_val):
                        channels_to_warm.add(cid_val)
        except Exception as e:
            print(f"[Bridge] Error reading sessions for history warming: {e}")

    # Ensure all configured home channels (for Zero) and primary channel are warmed
    if active_role == "zero":
        rules = get_runtime_rules()
        for hc_id in rules.get("home_channel_ids", []):
            if str(hc_id).isdigit():
                channels_to_warm.add(int(hc_id))
    channels_to_warm.add(primary_ch_id)

    for ch_id in channels_to_warm:
        try:
            target_ch = bot.get_channel(ch_id) or await bot.fetch_channel(ch_id)
            if target_ch:
                asyncio.create_task(
                    warm_channel_history(
                        target_ch,
                        limit=25,
                        bot=bot,
                        turn_queue=turn_queue,
                        ext_turn_queue=ext_turn_queue,
                        reload_fn=reload_fn,
                    )
                )
        except Exception as e:
            print(f"[Bridge] Could not fetch channel {ch_id} for history warming: {e}")





def record_unconsumed_steers_on_turn_exit(channel_id: int | str) -> None:
    """Record any pending soft-steer IDs still unconsumed when a turn tears down."""
    try:
        pending = peek_pending_steers(channel_id)
    except Exception:
        return
    if not pending:
        return
    for entry in pending:
        sid = entry.get("steer_id")
        if sid:
            _unconsumed_on_turn_exit.add(str(sid))
    if len(_unconsumed_on_turn_exit) > 500:
        keep = list(_unconsumed_on_turn_exit)[-250:]
        _unconsumed_on_turn_exit.clear()
        _unconsumed_on_turn_exit.update(keep)


def _resolve_active_original_prompt(channel_id: int) -> str | None:
    """Resolve the active turn's original prompt from memory or in-flight disk state."""
    orig_prompt = channel_active_prompts.get(channel_id)
    if not orig_prompt:
        try:
            in_flight_data = get_in_flight()
            if isinstance(in_flight_data, dict):
                orig_prompt = in_flight_data.get(str(channel_id), {}).get("prompt")
        except Exception:
            pass
    return orig_prompt


def _build_queue_item(
    *,
    msg: discord.Message,
    channel_id: int,
    prompt: str,
    raw_prompt: str,
    author_name: str,
    attachments: list[str],
    mode: str,
    is_steer: bool,
    original_task: str | None = None,
    extra_item_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a normalized turn queue payload for home or external turn dispatchers."""
    item: dict[str, Any] = {
        "prompt": prompt,
        "raw_prompt": raw_prompt,
        "status_msg": None,
        "reply_target": msg,
        "attachments": attachments,
        "is_steer": is_steer,
        "mode": mode,
        "channel_id": channel_id,
        "author_id": msg.author.id,
        "author_name": author_name,
        "queued_at": time.perf_counter(),
    }
    if is_steer:
        item["original_task"] = original_task
    if extra_item_fields:
        item.update(extra_item_fields)
    return item


async def _execute_hard_steer(
    *,
    channel_id: int,
    target_proc: Any,
    msg: discord.Message,
    turn_queue: Any,
    new_directive: str,
    author_name: str,
    attachments: list[str],
    mode: str,
    is_group: bool,
    is_thread_channel: bool,
    orig_prompt: str | None,
    extra_item_fields: dict[str, Any] | None = None,
) -> None:
    """Execute immediate SIGINT + formatted steer-prompt queue respawn."""
    global active_status_msg

    already_steering = channel_id in steering_channels
    if not already_steering:
        steering_channels.add(channel_id)
        try:
            target_proc.send_signal(signal.SIGINT)
        except Exception as se:
            label = "external group " if is_group else ""
            print(f"[Bridge] Warning sending SIGINT for {label}steering in {channel_id}: {se}")

    if mode == "home":
        target_st_msg = channel_active_status_msgs.get(channel_id) or (
            active_status_msg if channel_id == TARGET_CHANNEL_ID else None
        )
        if target_st_msg and not is_thread_channel:
            try:
                await target_st_msg.edit(content="~~⏳ [Task paused by new directive below]~~")
            except Exception as e:
                print(f"[Bridge] Failed to edit old status message: {e}")
            if channel_id == TARGET_CHANNEL_ID:
                active_status_msg = None
            channel_active_status_msgs.pop(channel_id, None)

    try:
        await msg.channel.typing()
    except Exception:
        pass

    if not orig_prompt:
        orig_prompt = _resolve_active_original_prompt(channel_id)

    try:
        steer_prompt = format_steering_prompt(
            new_directive=new_directive,
            original_task=orig_prompt,
            author_name=author_name if is_group else None,
            is_group=is_group,
        )
        if is_group:
            print(
                f"[Bridge] Silently steering in-flight external turn for new message from {author_name}"
            )
        await turn_queue.put(
            _build_queue_item(
                msg=msg,
                channel_id=channel_id,
                prompt=steer_prompt,
                raw_prompt=new_directive,
                author_name=author_name,
                attachments=attachments,
                mode=mode,
                is_steer=True,
                original_task=orig_prompt,
                extra_item_fields=extra_item_fields,
            )
        )
    except Exception as steer_err:
        label = "external group " if is_group else ""
        print(f"[Bridge] Error formatting {label}steering prompt: {steer_err}")
        if not already_steering:
            steering_channels.discard(channel_id)
        await turn_queue.put(
            _build_queue_item(
                msg=msg,
                channel_id=channel_id,
                prompt=new_directive,
                raw_prompt=new_directive,
                author_name=author_name,
                attachments=attachments,
                mode=mode,
                is_steer=False,
                extra_item_fields=extra_item_fields,
            )
        )


async def _watch_soft_steer_drain(
    *,
    channel_id: int,
    steer_id: str,
    target_proc: Any,
    msg: discord.Message,
    turn_queue: Any,
    new_directive: str,
    author_name: str,
    attachments: list[str],
    mode: str,
    is_group: bool,
    is_thread_channel: bool,
    orig_prompt: str | None,
    timeout_seconds: float,
    extra_item_fields: dict[str, Any] | None = None,
    poll_interval: float = 0.2,
) -> None:
    """Wait up to timeout_seconds for hook consumption; fall back to SIGINT or normal enqueue."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        if steer_id in _unconsumed_on_turn_exit:
            _unconsumed_on_turn_exit.discard(steer_id)
            cancel_pending_steer(channel_id, steer_id)
            await turn_queue.put(
                _build_queue_item(
                    msg=msg,
                    channel_id=channel_id,
                    prompt=new_directive,
                    raw_prompt=new_directive,
                    author_name=author_name,
                    attachments=attachments,
                    mode=mode,
                    is_steer=False,
                    extra_item_fields=extra_item_fields,
                )
            )
            return

        if not is_steer_pending(channel_id, steer_id):
            return

        if getattr(target_proc, "returncode", None) is not None:
            if cancel_pending_steer(channel_id, steer_id) or steer_id in _unconsumed_on_turn_exit:
                _unconsumed_on_turn_exit.discard(steer_id)
                await turn_queue.put(
                    _build_queue_item(
                        msg=msg,
                        channel_id=channel_id,
                        prompt=new_directive,
                        raw_prompt=new_directive,
                        author_name=author_name,
                        attachments=attachments,
                        mode=mode,
                        is_steer=False,
                        extra_item_fields=extra_item_fields,
                    )
                )
            return

        current_phase = get_channel_turn_phase(channel_id)
        now_mono = time.monotonic()
        if current_phase in ("streaming_text", "finalizing") or now_mono >= deadline:
            if cancel_pending_steer(channel_id, steer_id):
                await _execute_hard_steer(
                    channel_id=channel_id,
                    target_proc=target_proc,
                    msg=msg,
                    turn_queue=turn_queue,
                    new_directive=new_directive,
                    author_name=author_name,
                    attachments=attachments,
                    mode=mode,
                    is_group=is_group,
                    is_thread_channel=is_thread_channel,
                    orig_prompt=orig_prompt,
                    extra_item_fields=extra_item_fields,
                )
            return

        remaining = deadline - now_mono
        await asyncio.sleep(min(poll_interval, max(0.01, remaining)))


async def attempt_hybrid_steering(
    *,
    msg: discord.Message,
    channel_id: int,
    turn_queue: Any,
    new_directive: str,
    raw_directive: str | None = None,
    author_name: str = "",
    attachments: list[str] | None = None,
    mode: str = "home",
    is_group: bool = False,
    is_thread_channel: bool = False,
    rules: dict[str, Any] | None = None,
    extra_item_fields: dict[str, Any] | None = None,
) -> bool:
    """Attempt soft hook-based steering mid-tool-loop with 2.5s SIGINT fallback.

    Returns True if the incoming message was handled as a mid-turn steer (soft or hard),
    or False if no active turn is steerable / steering is disabled for this channel.
    """
    if is_steering_disabled(channel_id, rules):
        return False

    target_proc = channel_active_procs.get(channel_id)
    if target_proc is None or getattr(target_proc, "returncode", None) is not None:
        return False

    att_list = list(attachments or [])
    orig_prompt = _resolve_active_original_prompt(channel_id)
    is_abort = is_hard_abort_directive(new_directive) or (
        bool(raw_directive) and is_hard_abort_directive(raw_directive)
    )
    soft_eligible = (
        is_hybrid_steering_enabled(rules)
        and (channel_id not in steering_channels)
        and not is_abort
        and get_channel_turn_phase(channel_id) == "tool_loop"
    )

    if soft_eligible:
        steer_entry = enqueue_soft_steer(
            channel_id,
            new_directive,
            author_name=author_name or None,
            is_group=is_group,
            original_task=orig_prompt,
        )
        steer_id = steer_entry["steer_id"]
        try:
            await msg.channel.typing()
        except Exception:
            pass
        timeout_seconds = get_hook_drain_timeout_seconds(rules)
        task = asyncio.create_task(
            _watch_soft_steer_drain(
                channel_id=channel_id,
                steer_id=steer_id,
                target_proc=target_proc,
                msg=msg,
                turn_queue=turn_queue,
                new_directive=new_directive,
                author_name=author_name,
                attachments=att_list,
                mode=mode,
                is_group=is_group,
                is_thread_channel=is_thread_channel,
                orig_prompt=orig_prompt,
                timeout_seconds=timeout_seconds,
                extra_item_fields=extra_item_fields,
            )
        )
        channel_soft_steer_tasks.add(task)
        task.add_done_callback(channel_soft_steer_tasks.discard)
        return True

    try:
        purge_channel_steers(channel_id)
    except Exception:
        pass
    await _execute_hard_steer(
        channel_id=channel_id,
        target_proc=target_proc,
        msg=msg,
        turn_queue=turn_queue,
        new_directive=new_directive,
        author_name=author_name,
        attachments=att_list,
        mode=mode,
        is_group=is_group,
        is_thread_channel=is_thread_channel,
        orig_prompt=orig_prompt,
        extra_item_fields=extra_item_fields,
    )
    return True


BRIEF_CONFIG_PATH = Path("/workspace/memory/private/brief/config.toml")
BRIEF_STATE_DIR = Path("/workspace/data/brief")
BRIEF_MEMORY_DIR = Path("/workspace/memory/private/brief")
BRIEF_SECRETS_PATH: Path | None = Path("/secrets/env.json")
FORGE_DB_PATH = Path("/workspace/data/forge.db")
_DEFAULT_BRIEF_CONFIG_PATH = BRIEF_CONFIG_PATH
_IVY_BASEBALL_CHANNEL_ID = BASEBALL_CHANNEL_ID
_UNSET = object()

BRIEF_ZERO_ESCALATION_PREFIX = "📡 **[BRIEF Escalation to Zero]:**"
_BRIEF_ZERO_ESCALATION_PLAIN_PREFIX = "📡 [BRIEF Escalation to Zero]:"
_BRIEF_ESCALATION_PROMPT_TAG = "[ESCALATION FROM BRIEF IN #brief]:"
_BRIEF_ESCALATION_CASCADE_COOLDOWN_SECONDS = 4.0
_BRIEF_ESCALATION_MAX_CONSECUTIVE = 2
_BRIEF_ESCALATION_LOOP_WINDOW_SECONDS = 300.0
_PROCESSED_BRIEF_ESCALATION_MSG_IDS: set[int | str] = set()
_brief_escalation_streak: dict[int, int] = {}
_brief_escalation_last_ts: dict[int, float] = {}


def _reset_brief_escalation_guard(channel_id: int | str) -> None:
    """Clear consecutive BRIEF->Zero escalation streak after owner participation in `#brief`."""
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return
    _brief_escalation_streak[cid] = 0


def _is_brief_zero_escalation_message(
    msg: Any,
    bot: Any,
    content: str,
) -> bool:
    """Return True strictly for explicit BRIEF->Zero escalation handoffs in `#brief`."""
    if is_vulcan_agent() or _is_ivy_agent(bot):
        return False

    author = getattr(msg, "author", None)
    if author is None or not getattr(author, "bot", False):
        return False

    raw_ch_id = getattr(getattr(msg, "channel", None), "id", None)
    if not isinstance(raw_ch_id, (int, str)):
        return False
    try:
        ch_id = int(raw_ch_id)
    except (TypeError, ValueError):
        return False
    if ch_id != _resolve_default_brief_channel_id():
        return False

    # Drop automated inline bot reply chains at the front door to prevent reply-chain loops.
    if getattr(msg, "reference", None) is not None:
        return False

    author_id = getattr(author, "id", None)
    if author_id in {IVY_USER_ID, VULCAN_USER_ID}:
        return False

    text = str(content or "").strip()
    if not (
        text.startswith(BRIEF_ZERO_ESCALATION_PREFIX)
        or text.startswith(_BRIEF_ZERO_ESCALATION_PLAIN_PREFIX)
    ):
        return False
    if _BRIEF_ESCALATION_PROMPT_TAG in text:
        return False

    bot_user = getattr(bot, "user", None) if bot is not None else None
    bot_id = getattr(bot_user, "id", None)
    webhook_id = getattr(msg, "webhook_id", None)
    raw_name = (
        getattr(author, "display_name", None)
        or getattr(author, "name", None)
        or ""
    )
    author_name = str(raw_name).strip().lower()
    is_brief_sender = bool(
        webhook_id is not None
        or author_id == ZERO_USER_ID
        or (bot_id is not None and author_id == bot_id)
        or author_name.startswith("brief")
    )
    if not is_brief_sender:
        return False

    mentions = getattr(msg, "mentions", None) or ()
    has_zero_mention = (
        (bot_user is not None and bot_user in mentions)
        or f"<@{ZERO_USER_ID}>" in text
        or f"<@!{ZERO_USER_ID}>" in text
        or (
            isinstance(bot_id, (int, str))
            and (f"<@{bot_id}>" in text or f"<@!{bot_id}>" in text)
        )
    )
    return bool(has_zero_mention)


def _check_and_record_brief_escalation_guard(msg: Any, channel_id: int) -> bool:
    """Enforce dedupe, 4s cascade cooldown, and consecutive streak cap on BRIEF escalations."""
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return False

    raw_msg_id = getattr(msg, "id", None)
    msg_key: int | str | None = (
        raw_msg_id if isinstance(raw_msg_id, (int, str)) and str(raw_msg_id).strip() else None
    )
    if msg_key is not None and msg_key in _PROCESSED_BRIEF_ESCALATION_MSG_IDS:
        print(f"[Bridge] #brief: Duplicate BRIEF escalation message {msg_key}. Dropping.")
        return False

    now = time.time()
    last_reply = channel_last_bot_reply.get(cid, 0.0)
    if (now - last_reply) < _BRIEF_ESCALATION_CASCADE_COOLDOWN_SECONDS:
        print(
            f"[Bridge] #brief: 4s cascade cooldown active ({now - last_reply:.2f}s < 4.0s). "
            "Dropping BRIEF escalation."
        )
        return False

    last_esc_ts = _brief_escalation_last_ts.get(cid, 0.0)
    if (now - last_esc_ts) > _BRIEF_ESCALATION_LOOP_WINDOW_SECONDS:
        _brief_escalation_streak[cid] = 0

    streak = _brief_escalation_streak.get(cid, 0)
    if streak >= _BRIEF_ESCALATION_MAX_CONSECUTIVE:
        print(
            f"[Bridge] #brief: BRIEF->Zero escalation loop guard active "
            f"(streak={streak} >= {_BRIEF_ESCALATION_MAX_CONSECUTIVE}). Dropping until owner reply."
        )
        return False

    if msg_key is not None:
        _PROCESSED_BRIEF_ESCALATION_MSG_IDS.add(msg_key)
        if len(_PROCESSED_BRIEF_ESCALATION_MSG_IDS) > 500:
            keep = list(_PROCESSED_BRIEF_ESCALATION_MSG_IDS)[-250:]
            _PROCESSED_BRIEF_ESCALATION_MSG_IDS.clear()
            _PROCESSED_BRIEF_ESCALATION_MSG_IDS.update(keep)

    channel_last_bot_reply[cid] = now
    _brief_escalation_last_ts[cid] = now
    _brief_escalation_streak[cid] = streak + 1
    return True


def _is_ivy_agent(bot: discord.Client | None = None) -> bool:
    """Backwards-compatible wrapper around bridge_state.is_ivy_agent()."""
    if is_ivy_agent():
        return True
    if TARGET_CHANNEL_ID == BASEBALL_CHANNEL_ID:
        return True
    bot_user = getattr(bot, "user", None) if bot is not None else None
    return getattr(bot_user, "id", None) == IVY_USER_ID


def _resolve_default_brief_channel_id() -> int:
    try:
        from tools.brief.config import DEFAULT_CHANNEL_ID

        return int(DEFAULT_CHANNEL_ID)
    except Exception:
        return int(BRIEF_CHANNEL_ID)


def _lookup_referenced_brief_proposal(ref_msg_id: Any, db_path: Path) -> dict[str, Any] | None:
    """Look up a staged or resolved `brief_proposal` Decision Card by Discord message ID."""
    if ref_msg_id is None or not isinstance(ref_msg_id, (int, str)) or not db_path.is_file():
        return None
    ref_str = str(ref_msg_id).strip()
    if not ref_str:
        return None
    ref_int = int(ref_str) if ref_str.isdigit() else None

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=1500;")
        col_rows = conn.execute("PRAGMA table_info(forge_decisions)").fetchall()
        columns = {str(r["name"]) for r in col_rows}
        if not columns or "handler_type" not in columns or "payload_json" not in columns:
            return None

        msg_cols = [c for c in ("message_id", "discord_msg_id") if c in columns]
        if not msg_cols:
            return None

        where_clauses: list[str] = []
        params: list[Any] = []
        for col in msg_cols:
            if ref_int is not None:
                where_clauses.append(f"({col} = ? OR CAST({col} AS TEXT) = ?)")
                params.extend([ref_int, ref_str])
            else:
                where_clauses.append(f"CAST({col} AS TEXT) = ?")
                params.append(ref_str)

        order_sql = "ORDER BY created_at DESC" if "created_at" in columns else ""
        status_col = "status" if "status" in columns else "'' AS status"
        id_col = "id" if "id" in columns else "'' AS id"
        sql = (
            f"SELECT {id_col}, payload_json, {status_col} "
            "FROM forge_decisions "
            f"WHERE handler_type = 'brief_proposal' AND ({' OR '.join(where_clauses)}) "
            f"{order_sql} LIMIT 1"
        )
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None

        raw_payload = row["payload_json"]
        payload: dict[str, Any] = {}
        if isinstance(raw_payload, str) and raw_payload.strip():
            parsed = json.loads(raw_payload)
            if isinstance(parsed, dict):
                payload = parsed

        proposal_id = str(payload.get("proposal_id") or row["id"] or "").strip()
        if not proposal_id:
            return None

        raw_args = payload.get("args")
        args_val = raw_args if isinstance(raw_args, dict) else {}
        return {
            "proposal_id": proposal_id,
            "action": str(payload.get("action") or "").strip(),
            "args": args_val,
            "reason": str(payload.get("reason") or "").strip(),
            "status": str(row["status"] or "").strip(),
            "decision_id": str(row["id"] or "").strip(),
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _enqueue_trusted_brief_queue_event(
    cfg: Any,
    *,
    body: str,
    external_id: str,
    received_at: float | None = None,
    fallback_sender: str = "Owner",
) -> int | None:
    """Initialize BriefQueue with allowlisted senders and enqueue a trusted `#brief` event."""
    from tools.brief.queue import BriefQueue

    queue = BriefQueue(
        cfg.db_path,
        allowlisted_senders=cfg.allowlisted_emails,
    )
    queue.init_db()
    sender = cfg.allowlisted_emails[0] if cfg.allowlisted_emails else fallback_sender
    return queue.enqueue_event(
        source="discord",
        key="brief",
        target_tag="intake/discord/brief",
        external_id=external_id,
        sender=sender,
        body=body,
        received_at=received_at,
    )


def _enqueue_brief_discord_message(
    *,
    ch_id: int,
    author_name: str,
    text: str,
    external_id: str,
    received_at: float,
    ref_msg_id: int | str | None,
    cfg_path: Path,
    state_dir: Path,
    memory_dir: Path,
    secrets_path: Path | None,
    db_path: Path,
) -> bool:
    """Load BRIEF config, attach referenced proposal context if any, and enqueue Discord message."""
    if not cfg_path.is_file():
        return False

    from tools.brief.config import BriefConfig, is_kill_switch_active

    cfg = BriefConfig.load(
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=secrets_path,
    )
    default_ch_id = _resolve_default_brief_channel_id()
    target_channel_id = int(getattr(cfg, "channel_id", default_ch_id) or default_ch_id)
    if ch_id != target_channel_id:
        return False
    if is_kill_switch_active(cfg):
        return False

    body_lines = [f"Author: {author_name}", "", text]
    if ref_msg_id is not None:
        proposal_ctx = _lookup_referenced_brief_proposal(ref_msg_id, db_path)
        if proposal_ctx is not None:
            args_json = json.dumps(
                proposal_ctx.get("args") or {},
                sort_keys=True,
                ensure_ascii=False,
            )
            body_lines.extend(
                [
                    "",
                    "[REFERENCED BRIEF PROPOSAL]",
                    f"proposal_id: {proposal_ctx['proposal_id']}",
                    f"action: {proposal_ctx['action']}",
                    f"args: {args_json}",
                    f"reason: {proposal_ctx['reason']}",
                    f"status: {proposal_ctx['status']}",
                ]
            )

    body_lines.extend(
        [
            "",
            "[ZERO ESCALATION PROTOCOL (READ-ONLY CONTAINER BOUNDARY)]:",
            (
                "You run in a read-only container with no write access to host-side code, "
                "sidecars, `/workspace` source files, Docker/homelab services, or system operations. "
                "If the owner's request requires Zero's help (host-side code/sidecar/prompt changes, "
                "homelab/Docker/HA/system ops, or anything outside BRIEF's read-only inbox/schedule/task scope), "
                "do NOT ask the owner to manually tag or re-ask Zero. Instead, reply with ONLY this single "
                f"JSON object so BRIEF automatically dispatches a bot-to-bot handoff to Zero (<@{ZERO_USER_ID}>):"
            ),
            (
                '{"verdict": "ESCALATE_ZERO", "type": "zero_escalation", '
                '"request": "<clear actionable summary of the owner request>", '
                '"context": "<relevant context from memory, referenced card, or thread>", '
                '"reason": "<brief reason why this requires Zero>"}'
            ),
            "",
            "[COMPLETION RECEIPT RULE]:",
            (
                "If a straightforward routine action (archiving email, setting a reminder/event, "
                "updating a task due date, or completing a Next-Step button) succeeds cleanly with "
                "no errors, partial failures, or clarifying questions needed, reply with ONLY "
                "`[REACT: ✅]` so BRIEF adds a ✅ reaction instead of posting a redundant Done message. "
                "For errors, partial failures, clarifying questions, or requested info, reply with normal text."
            ),
        ]
    )

    _enqueue_trusted_brief_queue_event(
        cfg,
        body="\n".join(body_lines),
        external_id=external_id,
        received_at=received_at,
        fallback_sender=author_name,
    )
    return True


_BRIEF_FYI_ACTIONS = frozenset({"archive", "draft", "calendar"})
_BRIEF_FYI_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def parse_brief_fyi_custom_id(raw_cid: str) -> tuple[str, str] | None:
    """Parse `brief_fyi:<action>:<thread_id>` into `(action, thread_id)`, or None if invalid."""
    if not isinstance(raw_cid, str):
        return None
    parts = raw_cid.split(":")
    if len(parts) != 3:
        return None
    prefix, action, thread_id = parts
    if prefix != "brief_fyi" or action not in _BRIEF_FYI_ACTIONS:
        return None
    if not _BRIEF_FYI_THREAD_ID_RE.fullmatch(thread_id):
        return None
    return action, thread_id


def _disable_clicked_brief_button(
    message: Any,
    target_cid: str,
    new_label: str,
) -> discord.ui.View | None:
    """Disable and relabel only the clicked `custom_id` button, keeping Link and sibling buttons enabled."""
    if message is None:
        return None
    view = discord.ui.View.from_message(message)
    matched = False
    for child in getattr(view, "children", ()):
        if getattr(child, "custom_id", None) == target_cid:
            child.disabled = True
            child.label = new_label
            matched = True
    return view if matched else None


def _extract_brief_card_context(message: Any) -> str:
    """Extract BRIEF card embed title/description or message content, capped at 1200 characters."""
    if message is None:
        return ""
    parts: list[str] = []
    embeds = getattr(message, "embeds", None) or ()
    if embeds:
        embed = embeds[0]
        if isinstance(embed, dict):
            title = embed.get("title")
            desc = embed.get("description")
        else:
            title = getattr(embed, "title", None)
            desc = getattr(embed, "description", None)
        if isinstance(title, str) and title.strip():
            parts.append(title.strip())
        if isinstance(desc, str) and desc.strip():
            parts.append(desc.strip())
    if not parts:
        raw_content = getattr(message, "content", None)
        if isinstance(raw_content, str) and raw_content.strip():
            parts.append(raw_content.strip())
    combined = "\n".join(parts).strip()
    return combined[:1200]


async def _defer_brief_interaction(interaction: Any) -> None:
    """Defer an interaction non-ephemerally if not already acknowledged."""
    try:
        resp = getattr(interaction, "response", None)
        if resp is None:
            return
        is_done = resp.is_done()
        if asyncio.iscoroutine(is_done):
            is_done = await is_done
        if not is_done:
            await resp.defer()
    except Exception:
        pass


async def _send_brief_followup(interaction: Any, content: str) -> None:
    """Send ephemeral user feedback via interaction followup (with response fallback)."""
    try:
        followup = getattr(interaction, "followup", None)
        send_fn = getattr(followup, "send", None) if followup is not None else None
        if callable(send_fn):
            await send_fn(content, ephemeral=True)
            return
        resp = getattr(interaction, "response", None)
        send_msg = getattr(resp, "send_message", None) if resp is not None else None
        if callable(send_msg):
            await send_msg(content, ephemeral=True)
    except Exception:
        pass


async def _apply_brief_button_disabled_state(
    interaction: Any,
    target_cid: str,
    new_label: str,
) -> bool:
    """Disable only the clicked button on the BRIEF card via edit_original_response or message.edit."""
    message = getattr(interaction, "message", None)
    if message is None:
        return False
    try:
        view = _disable_clicked_brief_button(message, target_cid, new_label)
    except Exception:
        return False
    if view is None:
        return False
    try:
        edit_orig = getattr(interaction, "edit_original_response", None)
        if callable(edit_orig):
            await edit_orig(view=view)
            return True
    except Exception:
        pass
    try:
        msg_edit = getattr(message, "edit", None)
        if callable(msg_edit):
            await msg_edit(view=view)
            return True
    except Exception:
        pass
    return False


def _is_missing_gmail_modify_error(err_msg: str) -> bool:
    low = str(err_msg or "").lower()
    return (
        "gmail.modify" in low
        or "missing required scope" in low
        or "http 403" in low
    )


async def _add_brief_message_reaction(message: Any, emoji: str = "✅") -> bool:
    """Add an emoji reaction to a Discord message, returning True on success."""
    if message is None:
        return False
    add_fn = getattr(message, "add_reaction", None)
    if not callable(add_fn):
        return False
    try:
        res = add_fn(emoji)
        if inspect.isawaitable(res):
            await res
        return True
    except Exception:
        return False


async def _execute_direct_brief_archive_thread(
    interaction: Any,
    *,
    raw_cid: str,
    thread_id: str,
    cfg: Any,
) -> tuple[bool, dict[str, Any] | str]:
    """Execute `gmail.archive_thread` directly, updating button state and reacting with ✅."""
    from tools.brief.actions import execute_action

    try:
        result = await asyncio.to_thread(
            execute_action,
            "gmail.archive_thread",
            {"thread_id": thread_id},
            cfg,
        )
    except Exception as exc:
        err_str = str(exc)
        if _is_missing_gmail_modify_error(err_str):
            await _send_brief_followup(
                interaction,
                f"⚠️ Cannot archive Gmail thread `{thread_id}`: BRIEF's gate write OAuth token needs re-auth with `gmail.modify` permission. Finish the gate token re-auth and try Archive again.",
            )
        else:
            await _send_brief_followup(
                interaction,
                f"⚠️ Failed to archive Gmail thread `{thread_id}`: {err_str}",
            )
        return False, err_str

    if isinstance(result, dict):
        err_count = int(result.get("error_count") or 0)
        errors_list = result.get("errors") or []
        if err_count > 0 or errors_list or result.get("archived") is False:
            await _send_brief_followup(
                interaction,
                f"⚠️ Failed to archive Gmail thread `{thread_id}` cleanly.",
            )
            return False, result

    await _apply_brief_button_disabled_state(interaction, raw_cid, "Archived")
    reacted = await _add_brief_message_reaction(getattr(interaction, "message", None), "✅")
    if not reacted:
        await _send_brief_followup(interaction, "Archived Gmail thread.")
    return True, result


async def handle_brief_fyi_button_interaction(
    interaction: discord.Interaction,
    bot: discord.Client | None = None,
    *,
    brief_config_path: Path | str | None = None,
    brief_state_dir: Path | str | None = None,
    brief_memory_dir: Path | str | None = None,
    brief_secrets_path: Any = _UNSET,
) -> dict[str, Any]:
    """Handle owner-gated `brief_fyi:<action>:<thread_id>` button clicks on Gmail FYI cards."""
    del bot
    raw_cid = str((getattr(interaction, "data", None) or {}).get("custom_id") or "")
    parsed = parse_brief_fyi_custom_id(raw_cid)
    await _defer_brief_interaction(interaction)
    if parsed is None:
        await _send_brief_followup(interaction, "⚠️ Invalid BRIEF triage button payload.")
        return {"ok": False, "error": "invalid_custom_id"}

    action, thread_id = parsed

    cfg_path = Path(brief_config_path) if brief_config_path is not None else BRIEF_CONFIG_PATH
    state_dir = Path(brief_state_dir) if brief_state_dir is not None else BRIEF_STATE_DIR
    memory_dir = Path(brief_memory_dir) if brief_memory_dir is not None else BRIEF_MEMORY_DIR
    raw_secrets = BRIEF_SECRETS_PATH if brief_secrets_path is _UNSET else brief_secrets_path
    secrets_path = Path(raw_secrets) if raw_secrets is not None else None

    if not cfg_path.is_file():
        await _send_brief_followup(
            interaction,
            "⚠️ BRIEF is not configured (missing config file).",
        )
        return {"ok": False, "action": action, "thread_id": thread_id, "error": "missing_config"}

    from tools.brief.config import BriefConfig, is_kill_switch_active

    cfg = await asyncio.to_thread(
        BriefConfig.load,
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=secrets_path,
    )
    if is_kill_switch_active(cfg):
        await _send_brief_followup(
            interaction,
            "⏸️ BRIEF is currently paused by the kill switch.",
        )
        return {"ok": False, "action": action, "thread_id": thread_id, "error": "kill_switch_active"}

    if action == "archive":
        ok, outcome = await _execute_direct_brief_archive_thread(
            interaction,
            raw_cid=raw_cid,
            thread_id=thread_id,
            cfg=cfg,
        )
        if not ok:
            return {"ok": False, "action": action, "thread_id": thread_id, "error": outcome}
        return {
            "ok": True,
            "action": action,
            "thread_id": thread_id,
            "result": outcome,
        }

    card_ctx = _extract_brief_card_context(getattr(interaction, "message", None))
    raw_inter_id = getattr(interaction, "id", None)
    inter_id_str = (
        str(raw_inter_id).strip()
        if isinstance(raw_inter_id, (int, str)) and str(raw_inter_id).strip()
        else ""
    )
    external_id = (
        f"brief_fyi:{action}:{thread_id}:{inter_id_str}"
        if inter_id_str
        else f"brief_fyi:{action}:{thread_id}:{int(time.time() * 1000)}:{uuid.uuid4().hex[:6]}"
    )

    if action == "draft":
        body_lines = [
            "Author: Ryan (via BRIEF Draft Reply button)",
            "",
            f"Action requested: Draft a reply to Gmail thread `{thread_id}`.",
            "",
            "Instructions for BRIEF:",
            f"- Inspect the `From`, `Reply-To`, `Sender`, `List-Id`, `List-Post`, and relay headers on Gmail thread `{thread_id}` before proposing `gmail.create_draft`.",
            "- Check whether replying would address an individual sender or hit a group broadcast relay (such as Konstella or a mailing list).",
            "- If replying targets the individual sender safely, propose a `gmail.create_draft` to that individual sender with the appropriate `thread_id`, `subject`, and `body`.",
            "- If replying would hit a group broadcast relay like Konstella (or a no-reply address), warn Ryan in `#brief` instead of proposing a broadcast reply.",
        ]
        new_label = "Draft Requested"
        confirm_msg = f"📝 Requested a reply draft for thread `{thread_id}` — BRIEF will inspect sender/relay headers before proposing a draft in #brief."
    else:
        body_lines = [
            "Author: Ryan (via BRIEF Check Calendar button)",
            "",
            f"Action requested: Check Ryan's calendars for Gmail thread `{thread_id}`.",
            "",
            "Instructions for BRIEF:",
            f"- Review Gmail thread `{thread_id}` and the card summary below for specific dates, times, or fuzzy scheduling windows.",
            "- Check Ryan's calendars around those dates/windows and report availability and any conflicts concisely in `#brief`.",
        ]
        new_label = "Checking Calendar"
        confirm_msg = f"📅 Checking your calendars for thread `{thread_id}` — BRIEF will post availability and conflicts in #brief."

    if card_ctx:
        body_lines.extend(["", "[BRIEF CARD CONTEXT]", card_ctx])

    try:
        event_id = await asyncio.to_thread(
            _enqueue_trusted_brief_queue_event,
            cfg,
            body="\n".join(body_lines),
            external_id=external_id,
            received_at=time.time(),
            fallback_sender="Owner",
        )
    except Exception as exc:
        await _send_brief_followup(
            interaction,
            f"⚠️ Failed to queue BRIEF `{action}` request for `{thread_id}`: {exc}",
        )
        return {"ok": False, "action": action, "thread_id": thread_id, "error": str(exc)}

    await _apply_brief_button_disabled_state(interaction, raw_cid, new_label)
    await _send_brief_followup(interaction, confirm_msg)
    return {
        "ok": True,
        "action": action,
        "thread_id": thread_id,
        "event_id": event_id,
        "external_id": external_id,
    }


_BRIEF_NEXT_IDX_RE = re.compile(r"^[0-9]+$")
_BRIEF_NEXT_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_GMAIL_OPEN_URL_RE = re.compile(
    r"^https://mail\.google\.com/mail/u/\d+/#all/([A-Za-z0-9_-]{1,80})(?:[/?#].*)?$"
)
_BRIEF_SINGLE_ARCHIVE_LABEL_RE = re.compile(
    r"^archive(?:\s+this)?(?:\s+(?:email|thread|message))?$",
    re.IGNORECASE,
)
_BRIEF_RESCHEDULE_LABEL_RE = re.compile(
    r"\b(?:reschedule|defer|postpone|snooze)\b"
    r"|\b(?:move|push)\b.*\b(?:task|tasks|overdue|due)\b",
    re.IGNORECASE,
)
_BRIEF_CALENDAR_HINT_RE = re.compile(
    r"\b(?:calendar|event|events|meeting|meetings|appointment|appointments|invite|call)\b",
    re.IGNORECASE,
)


def _extract_gmail_thread_id_from_message(message: Any) -> str | None:
    """Extract a validated Gmail thread_id from an 'Open in Gmail' Link button URL."""
    if message is None:
        return None
    rows = getattr(message, "components", None) or ()
    for row in rows:
        if isinstance(row, dict):
            children = row.get("components") or row.get("children") or ()
            candidates = [row, *children]
        else:
            children = getattr(row, "children", None) or getattr(row, "components", None) or ()
            candidates = [row, *children]
        for comp in candidates:
            url = comp.get("url") if isinstance(comp, dict) else getattr(comp, "url", None)
            if not isinstance(url, str):
                continue
            match = _GMAIL_OPEN_URL_RE.fullmatch(url.strip())
            if match is None:
                continue
            tid = match.group(1).strip()
            if tid and tid not in {".", ".."} and "@" not in tid:
                return tid
    return None


def _is_single_email_archive_label(label: str) -> bool:
    """Return True only for single-thread archive labels (not multi-thread digest labels)."""
    cleaned = " ".join(str(label or "").split()).strip()
    if not cleaned:
        return False
    return _BRIEF_SINGLE_ARCHIVE_LABEL_RE.fullmatch(cleaned) is not None


def _derive_brief_next_step_allowed_actions(label: str) -> tuple[str, ...] | None:
    """Derive optional `owner_confirm_token` action scope from a clicked Next-Step button label."""
    cleaned = " ".join(str(label or "").split()).strip()
    if not cleaned:
        return None
    if _BRIEF_RESCHEDULE_LABEL_RE.search(cleaned):
        if _BRIEF_CALENDAR_HINT_RE.search(cleaned):
            return ("calendar.update", "tasks.reschedule", "tasks.reschedule_batch")
        return ("tasks.reschedule", "tasks.reschedule_batch")
    return None


def _mint_brief_owner_confirm_token(
    cfg: Any,
    *,
    source_cid: str,
    ttl_seconds: float = 900.0,
    allowed_actions: Sequence[str] | str | None = None,
) -> str:
    """Mint a short-TTL single-use owner confirmation token in gate.db."""
    from tools.brief.gate import BriefGateStore

    store = BriefGateStore(cfg.gate_db_path)
    store.init_db()
    return store.mint_owner_confirm_token(
        ttl_seconds=ttl_seconds,
        allowed_actions=allowed_actions,
        source_cid=source_cid,
    )


def parse_brief_next_custom_id(raw_cid: str) -> tuple[int, str] | None:
    """Parse `brief_next:<idx>:<nonce>` into `(idx, nonce)`, or None if invalid."""
    if not isinstance(raw_cid, str):
        return None
    parts = raw_cid.split(":")
    if len(parts) != 3:
        return None
    prefix, idx_raw, nonce = parts
    if prefix != "brief_next":
        return None
    if not _BRIEF_NEXT_IDX_RE.fullmatch(idx_raw):
        return None
    if not _BRIEF_NEXT_NONCE_RE.fullmatch(nonce):
        return None
    return int(idx_raw), nonce


def _find_clicked_brief_button_label(message: Any, target_cid: str) -> str:
    """Walk `message.components` (discord.py objects or raw dicts) to return the label for `target_cid`."""
    if message is None or not isinstance(target_cid, str) or not target_cid:
        return ""
    rows = getattr(message, "components", None) or ()
    for row in rows:
        row_cid = row.get("custom_id") if isinstance(row, dict) else getattr(row, "custom_id", None)
        if row_cid == target_cid:
            row_label = row.get("label") if isinstance(row, dict) else getattr(row, "label", None)
            if isinstance(row_label, str) and row_label.strip():
                return row_label.strip()
        if isinstance(row, dict):
            children = row.get("components") or row.get("children") or ()
        else:
            children = getattr(row, "children", None) or getattr(row, "components", None) or ()
        for child in children:
            cid = child.get("custom_id") if isinstance(child, dict) else getattr(child, "custom_id", None)
            if cid != target_cid:
                continue
            label = child.get("label") if isinstance(child, dict) else getattr(child, "label", None)
            if isinstance(label, str) and label.strip():
                return label.strip()
    return ""


async def _send_brief_ephemeral_early(interaction: Any, content: str) -> None:
    """Send an ephemeral reply prior to deferring, falling back to followup if already acknowledged."""
    try:
        resp = getattr(interaction, "response", None)
        if resp is not None:
            is_done = resp.is_done()
            if asyncio.iscoroutine(is_done):
                is_done = await is_done
            if is_done is True:
                followup = getattr(interaction, "followup", None)
                send_fn = getattr(followup, "send", None) if followup is not None else None
                if callable(send_fn):
                    await send_fn(content, ephemeral=True)
                    return
            send_msg = getattr(resp, "send_message", None)
            if callable(send_msg):
                await send_msg(content, ephemeral=True)
                return
        followup = getattr(interaction, "followup", None)
        send_fn = getattr(followup, "send", None) if followup is not None else None
        if callable(send_fn):
            await send_fn(content, ephemeral=True)
    except Exception:
        pass


async def handle_brief_next_step_button_interaction(
    interaction: Any,
    bot: Any = None,
    *,
    brief_config_path: Path | str | None = None,
    brief_state_dir: Path | str | None = None,
    brief_memory_dir: Path | str | None = None,
    brief_secrets_path: Any = _UNSET,
) -> dict[str, Any]:
    """Handle owner-gated `brief_next:<idx>:<nonce>` next-step button clicks on BRIEF updates/digests."""
    del bot
    user = getattr(interaction, "user", None)
    if getattr(user, "id", None) != OWNER_USER_ID:
        await _send_brief_ephemeral_early(
            interaction,
            "🔒 Unauthorized: interactive controls are restricted to the bot owner.",
        )
        return {"ok": False, "error": "unauthorized"}

    raw_cid = str((getattr(interaction, "data", None) or {}).get("custom_id") or "")
    parsed = parse_brief_next_custom_id(raw_cid)
    await _defer_brief_interaction(interaction)
    if parsed is None:
        await _send_brief_followup(interaction, "⚠️ Invalid BRIEF next-step button payload.")
        return {"ok": False, "error": "invalid_custom_id"}

    idx, nonce = parsed
    message = getattr(interaction, "message", None)
    clicked_label = _find_clicked_brief_button_label(message, raw_cid) or "Selected next step"

    cfg_path = Path(brief_config_path) if brief_config_path is not None else BRIEF_CONFIG_PATH
    state_dir = Path(brief_state_dir) if brief_state_dir is not None else BRIEF_STATE_DIR
    memory_dir = Path(brief_memory_dir) if brief_memory_dir is not None else BRIEF_MEMORY_DIR
    raw_secrets = BRIEF_SECRETS_PATH if brief_secrets_path is _UNSET else brief_secrets_path
    secrets_path = Path(raw_secrets) if raw_secrets is not None else None

    if not cfg_path.is_file():
        await _send_brief_followup(
            interaction,
            "⚠️ BRIEF is not configured (missing config file).",
        )
        return {"ok": False, "index": idx, "nonce": nonce, "error": "missing_config"}

    from tools.brief.config import BriefConfig, is_kill_switch_active

    cfg = await asyncio.to_thread(
        BriefConfig.load,
        config_path=cfg_path,
        state_dir=state_dir,
        memory_dir=memory_dir,
        secrets_path=secrets_path,
    )
    if is_kill_switch_active(cfg):
        await _send_brief_followup(
            interaction,
            "⏸️ BRIEF is currently paused by the kill switch.",
        )
        return {"ok": False, "index": idx, "nonce": nonce, "error": "kill_switch_active"}

    thread_id = _extract_gmail_thread_id_from_message(message)
    if thread_id is not None and _is_single_email_archive_label(clicked_label):
        ok, outcome = await _execute_direct_brief_archive_thread(
            interaction,
            raw_cid=raw_cid,
            thread_id=thread_id,
            cfg=cfg,
        )
        if not ok:
            return {
                "ok": False,
                "index": idx,
                "nonce": nonce,
                "label": clicked_label,
                "action": "gmail.archive_thread",
                "thread_id": thread_id,
                "error": outcome,
            }
        return {
            "ok": True,
            "index": idx,
            "nonce": nonce,
            "label": clicked_label,
            "action": "gmail.archive_thread",
            "thread_id": thread_id,
            "direct_executed": True,
            "result": outcome,
        }

    allowed_actions = _derive_brief_next_step_allowed_actions(clicked_label)
    try:
        owner_confirm_token = await asyncio.to_thread(
            _mint_brief_owner_confirm_token,
            cfg,
            source_cid=raw_cid,
            allowed_actions=allowed_actions,
        )
    except Exception as exc:
        await _send_brief_followup(
            interaction,
            f"⚠️ Failed to authorize BRIEF next step `{clicked_label}`: {exc}",
        )
        return {
            "ok": False,
            "index": idx,
            "nonce": nonce,
            "label": clicked_label,
            "error": str(exc),
        }

    await _apply_brief_button_disabled_state(
        interaction,
        raw_cid,
        f"✓ {clicked_label}"[:80],
    )

    card_ctx = _extract_brief_card_context(message)
    raw_inter_id = getattr(interaction, "id", None)
    inter_id_str = (
        str(raw_inter_id).strip()
        if isinstance(raw_inter_id, (int, str)) and str(raw_inter_id).strip()
        else ""
    )
    external_id = (
        f"brief_next:{idx}:{nonce}:{inter_id_str}"
        if inter_id_str
        else f"brief_next:{idx}:{nonce}:{int(time.time() * 1000)}:{uuid.uuid4().hex[:6]}"
    )

    raw_msg_id = getattr(message, "id", None)
    msg_id_str = (
        str(raw_msg_id).strip()
        if isinstance(raw_msg_id, (int, str))
        and not isinstance(raw_msg_id, bool)
        and str(raw_msg_id).strip()
        else ""
    )
    raw_ch_id = getattr(interaction, "channel_id", None) or getattr(
        getattr(message, "channel", None), "id", None
    )
    ch_id_str = (
        str(raw_ch_id).strip()
        if isinstance(raw_ch_id, (int, str))
        and not isinstance(raw_ch_id, bool)
        and str(raw_ch_id).strip()
        else ""
    )

    body_lines = [
        "Author: Ryan (via BRIEF Next-Step button)",
        "",
        f"[NEXT-STEP BUTTON CLICKED]: {clicked_label}",
        f"[OWNER_CONFIRM_TOKEN]: {owner_confirm_token}",
    ]
    if thread_id is not None:
        body_lines.append(f"[GMAIL_THREAD_ID]: {thread_id}")
    if ch_id_str:
        body_lines.append(f"[DISCORD_CHANNEL_ID]: {ch_id_str}")
    if msg_id_str:
        body_lines.append(f"[DISCORD_MESSAGE_ID]: {msg_id_str}")
    body_lines.extend(
        [
            "",
            "[DIRECT EXECUTION INSTRUCTION]:",
            (
                "The owner confirmed this next step by clicking the #brief button. "
                "To execute an allowlisted action (`calendar.create`, `calendar.update`, "
                "`gmail.create_draft`, `gmail.archive_thread`, `gmail.archive_threads`, "
                "`tasks.reschedule`, `tasks.reschedule_batch`) immediately without staging a second "
                "Approve/Edit/Dismiss card, write ONE proposal JSON atomically to "
                "`[proposals_pending_dir: ...]` with `\"from_session\": \"intake/discord/brief\"` "
                "and include `\"owner_confirm_token\": \"<token above>\"`. "
                "Because `owner_confirm_token` is single-use, when rescheduling 2 or more tasks "
                "(e.g., overdue tasks to the weekend), ALWAYS use a single `tasks.reschedule_batch` "
                "proposal (`args: {\"tasks\": [{\"task_id\": ...}, ...], \"due\": \"YYYY-MM-DD\"}`) "
                "instead of looping `tasks.reschedule` one by one. "
                "When execution succeeds cleanly with no errors, partial failures, or follow-up "
                "questions needed, reply with ONLY `[REACT: ✅]` so BRIEF reacts with ✅ on this card "
                "instead of posting a redundant Done message."
            ),
            "",
            "[ORIGINAL BRIEF CARD CONTEXT]:",
            card_ctx if card_ctx else "(none)",
        ]
    )

    try:
        event_id = await asyncio.to_thread(
            _enqueue_trusted_brief_queue_event,
            cfg,
            body="\n".join(body_lines),
            external_id=external_id,
            received_at=time.time(),
            fallback_sender="owner",
        )
    except Exception as exc:
        await _send_brief_followup(
            interaction,
            f"⚠️ Failed to queue BRIEF next step `{clicked_label}`: {exc}",
        )
        return {
            "ok": False,
            "index": idx,
            "nonce": nonce,
            "label": clicked_label,
            "error": str(exc),
        }

    result_payload: dict[str, Any] = {
        "ok": True,
        "index": idx,
        "nonce": nonce,
        "label": clicked_label,
        "event_id": event_id,
        "external_id": external_id,
    }
    if msg_id_str:
        result_payload["message_id"] = msg_id_str
    return result_payload


async def _maybe_route_brief_channel_message(
    msg: discord.Message,
    bot: discord.Client,
    content: str,
    *,
    brief_config_path: Path | str | None = None,
    brief_state_dir: Path | str | None = None,
    brief_memory_dir: Path | str | None = None,
    brief_secrets_path: Any = _UNSET,
    forge_db_path: Path | str | None = None,
) -> bool:
    """Route owner messages in `#brief` directly into BRIEF's SQLite inbox queue."""
    if is_vulcan_agent() or is_ivy_agent() or (bot is not None and getattr(getattr(bot, "user", None), "id", None) == IVY_USER_ID):
        return False

    author = getattr(msg, "author", None)
    if author is None or getattr(author, "bot", False):
        return False
    if getattr(author, "id", None) != OWNER_USER_ID:
        return False

    raw_ch_id = getattr(getattr(msg, "channel", None), "id", None)
    if not isinstance(raw_ch_id, (int, str)):
        return False
    try:
        ch_id = int(raw_ch_id)
    except (TypeError, ValueError):
        return False

    cfg_path = Path(brief_config_path) if brief_config_path is not None else BRIEF_CONFIG_PATH
    if (
        brief_config_path is None
        and cfg_path == _DEFAULT_BRIEF_CONFIG_PATH
        and ch_id != _resolve_default_brief_channel_id()
    ):
        return False

    text = (content or "").strip()
    if not text or text.startswith("!"):
        return False

    bot_user = getattr(bot, "user", None) if bot is not None else None
    mentions = getattr(msg, "mentions", None) or ()
    if bot_user is not None and bot_user in mentions:
        return False
    bot_id = getattr(bot_user, "id", None)
    if isinstance(bot_id, (int, str)) and (f"<@{bot_id}>" in text or f"<@!{bot_id}>" in text):
        return False
    if re.match(r"^@zero(?=$|[\s:,;!?])", text, re.IGNORECASE):
        return False

    if not cfg_path.is_file():
        return False

    raw_display = getattr(author, "display_name", None)
    raw_name = getattr(author, "name", None)
    if isinstance(raw_display, str) and raw_display.strip():
        author_name = raw_display.strip()
    elif isinstance(raw_name, str) and raw_name.strip():
        author_name = raw_name.strip()
    else:
        author_name = "Owner"

    received_at = time.time()
    created_at = getattr(msg, "created_at", None)
    if created_at is not None and hasattr(created_at, "timestamp"):
        try:
            ts_val = float(created_at.timestamp())
            if ts_val > 0:
                received_at = ts_val
        except (TypeError, ValueError):
            pass

    raw_msg_id = getattr(msg, "id", None)
    msg_id_str = str(raw_msg_id).strip() if isinstance(raw_msg_id, (int, str)) else ""
    external_id = (
        f"discord:{msg_id_str}"
        if msg_id_str
        else f"discord:{int(received_at * 1000)}"
    )

    ref = getattr(msg, "reference", None)
    raw_ref_id = getattr(ref, "message_id", None) if ref is not None else None
    ref_msg_id = raw_ref_id if isinstance(raw_ref_id, (int, str)) else None

    state_dir = Path(brief_state_dir) if brief_state_dir is not None else BRIEF_STATE_DIR
    memory_dir = Path(brief_memory_dir) if brief_memory_dir is not None else BRIEF_MEMORY_DIR
    raw_secrets = BRIEF_SECRETS_PATH if brief_secrets_path is _UNSET else brief_secrets_path
    secrets_path = Path(raw_secrets) if raw_secrets is not None else None
    db_path = Path(forge_db_path) if forge_db_path is not None else FORGE_DB_PATH

    try:
        enqueued = await asyncio.to_thread(
            _enqueue_brief_discord_message,
            ch_id=ch_id,
            author_name=author_name,
            text=text,
            external_id=external_id,
            received_at=received_at,
            ref_msg_id=ref_msg_id,
            cfg_path=cfg_path,
            state_dir=state_dir,
            memory_dir=memory_dir,
            secrets_path=secrets_path,
            db_path=db_path,
        )
    except Exception as exc:
        print(f"[Bridge] Warning routing #brief message to BriefQueue: {exc}")
        return False

    if enqueued:
        try:
            await _send_one_typing(getattr(msg, "channel", None))
        except Exception as exc:
            print(f"[Bridge] Warning sending #brief typing indicator: {exc}")

    return bool(enqueued)


def _evaluate_ivy_baseball_message(
    *,
    msg: discord.Message,
    bot: discord.Client,
    content: str,
    is_owner_dm: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Apply Ivy's #baseball cross-bot etiquette (Ryan auto-reply, Zero yield, Last Word loop breaker)."""
    author_id = getattr(msg.author, "id", None)
    is_ryan = author_id == OWNER_USER_ID
    is_zero = author_id == ZERO_USER_ID
    is_bot = bool(getattr(msg.author, "bot", False))

    if is_bot and not is_zero:
        return False, content, {}

    stripped_for_ivy = re.sub(
        r"```.*?```|`[^`]*`|\(\s*@ivy\s*\)",
        "",
        content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    bot_id = str(bot.user.id) if getattr(bot, "user", None) else str(IVY_USER_ID)
    is_ivy_snowflake_tagged = (
        f"<@{bot_id}>" in stripped_for_ivy
        or f"<@!{bot_id}>" in stripped_for_ivy
        or f"<@{IVY_USER_ID}>" in stripped_for_ivy
        or f"<@!{IVY_USER_ID}>" in stripped_for_ivy
    )
    is_ivy_explicitly_tagged = is_ivy_snowflake_tagged or bool(
        re.search(r"@ivy\b", stripped_for_ivy, re.IGNORECASE)
    )
    is_ivy_mentioned = is_ivy_explicitly_tagged or bool(
        re.search(
            r"(?:^|[\s,;/])(?:hey\s+)?@?ivy(?:\b|[!?:,/])",
            content,
            re.IGNORECASE,
        )
    )

    ref = getattr(msg, "reference", None)
    ref_resolved = getattr(ref, "resolved", None) if ref is not None else None
    ref_author = getattr(ref_resolved, "author", None) if ref_resolved is not None else None
    ref_author_id = getattr(ref_author, "id", None) if ref_author is not None else None
    if ref_resolved is not None and ref_author is not None:
        references_zero = ref_author_id == ZERO_USER_ID
    else:
        references_zero = is_reply_to_zero(msg, bot=None)

    mentions = msg.mentions if isinstance(getattr(msg, "mentions", None), (list, tuple, set)) else ()
    role_mentions = msg.role_mentions if isinstance(getattr(msg, "role_mentions", None), (list, tuple, set)) else ()
    role_ids = [getattr(r, "id", None) for r in role_mentions]
    mentions_zero = (
        any(getattr(m, "id", None) == ZERO_USER_ID for m in mentions)
        or ZERO_ROLE_ID in role_ids
        or f"<@{ZERO_USER_ID}>" in content
        or f"<@!{ZERO_USER_ID}>" in content
        or f"<@&{ZERO_ROLE_ID}>" in content
        or bool(re.search(r"^\s*(?:hey\s+)?@?zero\b", content, re.IGNORECASE))
    )

    is_last_word = False
    last_word_streak = 0

    if not is_bot:
        try:
            from tools.last_word_protocol import unpause_bot
            unpause_bot(msg.channel.id, ZERO_USER_ID)
        except Exception as ue:
            print(f"[Bridge] Warning unpausing Zero on human message: {ue}")

        if (mentions_zero or references_zero) and not is_ivy_explicitly_tagged:
            return False, content, {}

        if not is_ryan and not is_ivy_mentioned and not is_owner_dm:
            return False, content, {}
    elif is_zero:
        if content.startswith("🔘") or "**Selected:**" in content:
            try:
                from tools.last_word_protocol import unpause_bot
                unpause_bot(msg.channel.id, ZERO_USER_ID)
            except Exception:
                pass
            return False, content, {}

        references_ryan = bool(ref_author_id == OWNER_USER_ID)
        if references_ryan and not is_ivy_snowflake_tagged:
            return False, content, {}
        if not is_ivy_explicitly_tagged:
            return False, content, {}

        from tools.last_word_protocol import check_last_word_condition, is_bot_paused
        paused, rem_sec, _ = is_bot_paused(msg.channel.id, ZERO_USER_ID, "Zero")
        if paused:
            print(
                f"[Bridge] #baseball: Zero is currently paused ({rem_sec:.1f}s remaining). Dropping message."
            )
            return False, content, {}

        try:
            rules = get_runtime_rules()
            lw_threshold = int(rules.get("ivy_last_word_threshold", 4))
            is_last_word, last_word_streak = check_last_word_condition(
                channel_id=msg.channel.id,
                bot_id=IVY_USER_ID,
                bot_name="Ivy",
                threshold=lw_threshold,
            )
            if is_last_word:
                print(
                    f"[Bridge] 🛑 Last Word Protocol TRIGGERED with Zero in #baseball (streak={last_word_streak})."
                )
        except Exception as lwe:
            print(f"[Bridge] Warning checking Last Word streak with Zero: {lwe}")

    cleaned = re.sub(rf"<@!?{re.escape(bot_id)}>", "", content)
    if str(IVY_USER_ID) != bot_id:
        cleaned = re.sub(rf"<@!?{IVY_USER_ID}>", "", cleaned)
    cleaned = cleaned.strip()
    has_raw_attachments = bool(getattr(msg, "attachments", None))
    if not cleaned and not has_raw_attachments:
        cleaned = "Hello Ivy"

    return True, cleaned, {
        "is_zero": is_zero,
        "is_last_word": is_last_word,
        "last_word_streak": last_word_streak,
    }


async def handle_message(
    msg: discord.Message,
    bot: discord.Client,
    home_turn_queue,
    ext_turn_queue,
    reload_fn=None,
    active_model_getter=None,
    active_model_setter=None,
):
    """Main routing engine for incoming Discord messages across Home and Crab Cavern."""
    global channel_last_bot_reply, active_status_msg, PROCESSED_BACKLOG_MSG_IDS

    if hasattr(msg, "id"):
        PROCESSED_BACKLOG_MSG_IDS.add(msg.id)
        if len(PROCESSED_BACKLOG_MSG_IDS) > 1000:
            to_keep = list(PROCESSED_BACKLOG_MSG_IDS)[-500:]
            PROCESSED_BACKLOG_MSG_IDS.clear()
            PROCESSED_BACKLOG_MSG_IDS.update(to_keep)

    content = msg.content.strip() if hasattr(msg, "content") else ""
    is_thread_channel = isinstance(msg.channel, discord.Thread)
    is_home = is_home_channel(msg.channel)
    is_ivy_proxy_escalation = (
        getattr(msg.channel, "id", None) == 1544953279664889888
        and content.startswith("📡 **[Ivy Escalation from #baseball]:**")
    )
    is_brief_zero_escalation = _is_brief_zero_escalation_message(msg, bot, content)

    # Always record message in channel history buffer for multi-agent situational awareness
    try:
        from tools.channel_history import record_message, get_recent_messages
        author_name = msg.author.display_name or msg.author.name
        ch_name = getattr(msg.channel, "name", str(msg.channel.id))
        reply_id = msg.reference.message_id if msg.reference else None
        reply_author = None
        reply_snip = None
        if msg.reference:
            resolved = getattr(msg.reference, "resolved", None)
            if resolved and hasattr(resolved, "author"):
                reply_author = getattr(resolved.author, "display_name", None) or getattr(resolved.author, "name", None)
                reply_snip = getattr(resolved, "clean_content", None) or getattr(resolved, "content", "")
        record_message(
            channel_id=msg.channel.id,
            channel_name=ch_name,
            author_name=author_name,
            is_bot=msg.author.bot,
            content=content,
            msg_id=msg.id,
            reply_to_id=reply_id,
            timestamp=msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC") if hasattr(msg, "created_at") else None,
            reply_to_author=reply_author,
            reply_to_snippet=reply_snip,
        )
        if len(get_recent_messages(msg.channel.id, limit=5)) <= 1:
            asyncio.create_task(
                warm_channel_history(
                    msg.channel,
                    limit=25,
                    bot=bot,
                    turn_queue=home_turn_queue,
                    ext_turn_queue=ext_turn_queue,
                    reload_fn=reload_fn,
                )
            )
    except Exception as e:
        print(f"[Bridge] Warning recording message to history: {e}")

    # Never reply to ourselves
    if (
        bot.user
        and msg.author.id == bot.user.id
        and not is_ivy_proxy_escalation
        and not is_brief_zero_escalation
    ):
        return

    msg_type = getattr(msg, "type", None)
    if isinstance(msg_type, discord.MessageType) and msg_type not in (discord.MessageType.default, discord.MessageType.reply):
        return

    is_ivy = is_ivy_agent()
    ivy_meta: dict[str, Any] = {}
    if is_ivy:
        is_owner_dm = (
            isinstance(msg.channel, discord.DMChannel)
            and getattr(msg.author, "id", None) == OWNER_USER_ID
        )
        if not is_home and not is_owner_dm:
            return
        should_process, cleaned_ivy_content, ivy_meta = _evaluate_ivy_baseball_message(
            msg=msg,
            bot=bot,
            content=content,
            is_owner_dm=is_owner_dm,
        )
        if not should_process:
            return
        content = cleaned_ivy_content
        is_home = True

    # Dedicated Excluded Channel Quarantine (e.g. #baseball dedicated exclusively to Ivy):
    # Owned exclusively by Ivy. Zero responds ONLY if:
    # 1. Ryan Brock (Owner) explicitly tags Zero or replies directly to Zero.
    # 2. Ivy (Assistant GM) explicitly tags Zero's snowflake or replies directly to Zero.
    # Zero NEVER evaluates ambient chatter or vocatives (e.g. "zero-leakage").
    if not is_ivy and is_excluded_channel(msg.channel):
        author_id = getattr(msg.author, "id", None)
        if author_id not in (OWNER_USER_ID, IVY_USER_ID):
            return

        bot_id = str(bot.user.id) if bot.user else "1542285964213358633"
        reply_to_zero = is_reply_to_zero(msg, bot)
        stripped_for_tag = re.sub(r"`[^`]*`|\(\s*@zero\s*\)", "", content, flags=re.IGNORECASE)
        has_explicit_tag = (
            f"<@{bot_id}>" in content or
            f"<@!{bot_id}>" in content or
            bool(re.search(r"@zero\b", stripped_for_tag, re.IGNORECASE))
        )

        if author_id == OWNER_USER_ID:
            # Human message in excluded channel strictly clears any active bot cooldown
            try:
                from tools.last_word_protocol import unpause_bot
                unpause_bot(msg.channel.id, "Ivy")
            except Exception as ue:
                print(f"[Bridge] Warning unpausing Ivy on owner message: {ue}")

            is_forge_ch = (
                getattr(msg.channel, "id", None) == FORGE_CHANNEL_ID
                or getattr(msg.channel, "parent_id", None) == FORGE_CHANNEL_ID
            )
            if not is_vulcan_agent() and is_vulcan_delegated() and is_forge_ch:
                if not has_explicit_tag:
                    return
            elif not has_explicit_tag and not reply_to_zero:
                return

        elif author_id == IVY_USER_ID:
            # In excluded channels (#baseball), Ivy must explicitly tag Zero.
            # Automated Discord message references (inline replies) from bots are dropped at the front door.
            if not has_explicit_tag:
                return

            # Check if Ivy is paused under Last Word Protocol
            from tools.last_word_protocol import is_bot_paused
            is_paused, remaining, _ = is_bot_paused(msg.channel.id, author_id, "Ivy")
            if is_paused:
                print(f"[Bridge] Excluded channel #{getattr(msg.channel, 'name', msg.channel.id)}: Ivy is paused under Last Word Protocol ({remaining:.1f}s remaining). Dropping.")
                return

            # 4-second cascade cooldown to prevent rapid-fire bot loops
            now = time.time()
            last_reply = channel_last_bot_reply.get(msg.channel.id, 0.0)
            if (now - last_reply) < 4.0:
                print(f"[Bridge] Excluded channel #{getattr(msg.channel, 'name', msg.channel.id)}: 4s cascade cooldown active ({now - last_reply:.2f}s < 4.0s). Dropping.")
                return
            channel_last_bot_reply[msg.channel.id] = now

    ZERO_OPS_CHANNEL_ID = 1544953279664889888
    if not is_ivy and is_home:
        author_id = getattr(msg.author, "id", None)
        if msg.channel.id == ZERO_OPS_CHANNEL_ID and author_id == OWNER_USER_ID:
            try:
                from tools.last_word_protocol import unpause_bot
                unpause_bot(msg.channel.id, "Ivy")
            except Exception as ue:
                print(f"[Bridge] Warning unpausing Ivy on owner message in #zero-ops: {ue}")
        if (
            msg.channel.id == _resolve_default_brief_channel_id()
            and author_id == OWNER_USER_ID
            and not msg.author.bot
        ):
            _reset_brief_escalation_guard(msg.channel.id)

        # Home Turf (#zero-chat & ops channels): strictly 1-on-1 pairing with Ryan,
        # EXCEPT in #zero-ops where Ivy (IVY_USER_ID) is permitted to escalate shared /opt/zero read-only or host issues via explicit @Zero mention,
        # and in #brief where BRIEF is permitted to escalate out-of-scope owner requests via explicit escalation prefix + @Zero mention.
        if msg.author.bot:
            if msg.channel.id == ZERO_OPS_CHANNEL_ID and (author_id == IVY_USER_ID or is_ivy_proxy_escalation):
                bot_id = str(bot.user.id) if bot.user else "1542285964213358633"
                stripped_for_tag = re.sub(r"`[^`]*`|\(\s*@zero\s*\)", "", content, flags=re.IGNORECASE)
                has_explicit_tag = (
                    f"<@{bot_id}>" in content or
                    f"<@!{bot_id}>" in content or
                    bool(re.search(r"@zero\b", stripped_for_tag, re.IGNORECASE))
                )
                if not has_explicit_tag and not is_ivy_proxy_escalation:
                    return

                from tools.last_word_protocol import is_bot_paused
                is_paused, remaining, _ = is_bot_paused(msg.channel.id, IVY_USER_ID, "Ivy")
                if is_paused:
                    print(f"[Bridge] #zero-ops: Ivy is paused under Last Word Protocol ({remaining:.1f}s remaining). Dropping.")
                    return

                now = time.time()
                last_reply = channel_last_bot_reply.get(msg.channel.id, 0.0)
                if (now - last_reply) < 4.0:
                    print(f"[Bridge] #zero-ops: 4s cascade cooldown active ({now - last_reply:.2f}s < 4.0s). Dropping.")
                    return
                channel_last_bot_reply[msg.channel.id] = now
            elif is_brief_zero_escalation:
                if not _check_and_record_brief_escalation_guard(msg, msg.channel.id):
                    return
            else:
                return

    # Ignore messages sent prior to current process startup (avoids replaying stale backlog on restart)
    msg_ts = msg.created_at.timestamp() if hasattr(msg, "created_at") else time.time()
    now_ts = time.time()
    if is_home:
        # For home channels (#zero-chat, #zero-ops), never drop recent user commands
        # Only drop if older than 15 minutes across extended outages
        if (now_ts - msg_ts) > 900.0:
            print(f"[Bridge] Dropping stale home message from {author_name} ({now_ts - msg_ts:.1f}s old)")
            return
    else:
        # For external channels, ignore messages older than 5 minutes or sent prior to startup
        if msg_ts < (BOT_BOOT_TIME - 5.0) or (now_ts - msg_ts) > 300.0:
            return



    rules = get_runtime_rules()

    # Route external / public / ambient messages
    if not is_home:
        handled = await route_external_message(
            msg=msg,
            bot=bot,
            content=content,
            author_name=author_name,
            home_turn_queue=home_turn_queue,
            ext_turn_queue=ext_turn_queue,
            reload_fn=reload_fn,
            rules=rules,
        )
        if handled:
            return

    # Route operator commands (resets, bot pause/unpause, Agora kill switch, restarts, model switching, sidecars)
    if not msg.author.bot:
        cmd_handled = await handle_operator_command(
            msg=msg,
            bot=bot,
            content=content,
            author_name=author_name,
            home_turn_queue=home_turn_queue,
            reload_fn=reload_fn,
            rules=rules,
            is_thread_channel=is_thread_channel,
            active_model_getter=active_model_getter,
            active_model_setter=active_model_setter,
        )
        if cmd_handled:
            return

    if await _maybe_route_brief_channel_message(msg, bot, content):
        return

    from tools.bridge_ambient import collect_message_and_reply_attachments
    saved_attachments = await collect_message_and_reply_attachments(msg)

    # Explicit Thread Triggers in #zero-chat root (human users only)
    if is_home and not is_thread_channel and not msg.author.bot and content:
        c_low = content.lower()
        if c_low.startswith("thread:") or c_low.startswith("parallel:") or c_low.startswith("/goal") or c_low.startswith("/plan"):
            clean_prompt = re.sub(r"^(thread:|parallel:)\s*", "", content, flags=re.IGNORECASE).strip()
            task_title = generate_concise_thread_title(clean_prompt)
            try:
                thread = await msg.create_thread(name=f"🧵 {task_title}", auto_archive_duration=1440)
                await msg.reply(f"🧵 *Spawned background task thread:* {thread.mention} *(#zero-chat remains free for new tasks)*")
                await home_turn_queue.put({
                    "prompt": clean_prompt,
                    "status_msg": None,
                    "reply_target": thread,
                    "attachments": saved_attachments,
                    "is_steer": False,
                    "mode": "home",
                    "channel_id": thread.id,
                    "is_thread_task": True,
                    "queued_at": time.perf_counter(),
                })
                return
            except Exception as te:
                print(f"[Bridge] Error creating explicit thread: {te}")

    # Build prompt content
    prompt_content = (content or "").strip()
    words = prompt_content.split()
    low_content = prompt_content.lower().rstrip(".?! ")
    is_lazy_home = bool(
        not prompt_content or
        re.fullmatch(r"[\^\s\.\?!]+", prompt_content) or
        low_content in (
            "^", "^^", "^^^", "this", "look", "see", "what?", "check this",
            "investigate", "check", "troubleshoot", "status", "why", "what happened",
            "fix", "fix this", "help", "update", "audit", "thoughts", "look into this"
        ) or
        (len(words) <= 2 and low_content.startswith(("check", "why", "investigate", "fix", "look", "what", "audit")))
    )
    if is_lazy_home and not saved_attachments and not msg.author.bot:
        recent_ctx = ""
        try:
            from tools.channel_history import format_channel_context
            hist = format_channel_context(msg.channel.id, limit=5, include_linked_channels=False)
            if hist and hist.strip():
                recent_ctx = f"\n\n[RECENT DISCORD CHANNEL CONTEXT (Preceding messages in this channel)]:\n{hist.strip()}"
        except Exception as e:
            print(f"[Bridge] Warning formatting channel history for lazy prompt: {e}")

        lazy_context = (
            "[OPERATIONAL DIRECTIVE - LAZY TYPER ADDRESSING]:\n"
            f"The user sent a minimal prompt ('{content.strip()}').\n"
            "Humans are lazy typers: review the preceding Discord channel history below and recent conversation context to identify the topic, alert, question, or task at hand and address it directly with full technical rigor."
            f"{recent_ctx}"
        )
        prompt_content = f"{lazy_context}\n\n{prompt_content}".strip()

    if saved_attachments:
        image_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
        has_images = any(Path(p).suffix.lower() in image_exts for p in saved_attachments)
        image_directive = (
            "\n\n[CRITICAL IMAGE INPUT INVARIANT]:\n"
            "One or more images are attached to this message. You MUST parse and inspect every image (using view_file) and understand its visual contents, error traces, screenshots, or diagrams as part of the primary input, EVEN IF the accompanying text message made no mention of the image."
            if has_images else ""
        )
        hint = "\n\n[Attached file(s) available via view_file tool]:\n" + "\n".join(f"- {p}" for p in saved_attachments)
        if is_lazy_home:
            recent_ctx = ""
            try:
                from tools.channel_history import format_channel_context
                hist = format_channel_context(msg.channel.id, limit=5, include_linked_channels=False)
                if hist and hist.strip():
                    recent_ctx = f"\n\n[RECENT DISCORD CHANNEL CONTEXT (Preceding messages in this channel)]:\n{hist.strip()}"
            except Exception:
                pass
            prompt_content = (
                f"[OPERATIONAL DIRECTIVE - LAZY TYPER & ATTACHMENT ADDRESSING]:\n"
                f"The user sent an attachment with a minimal prompt ('{content.strip()}').\n"
                "Humans are lazy typers: review the attached image/file(s) and preceding Discord channel history to address the active topic directly."
                f"{recent_ctx}"
            )
        prompt_content = (prompt_content or "Please inspect the attached file(s) and assist.") + hint + image_directive

    if not prompt_content:
        return

    if msg.channel.id == 1544953279664889888 and (getattr(msg.author, "id", None) == IVY_USER_ID or is_ivy_proxy_escalation):
        prompt_content = (
            "[UPSTREAM INFRASTRUCTURE ESCALATION FROM IVY (discord-ivy-agent) IN #zero-ops]:\n"
            "Ivy has escalated a shared /opt/zero read-only file bug, hook issue, or host-level blocker. "
            "Verify the root cause, apply and test the fix in /workspace, commit & push to main (which updates /opt/zero live inside Ivy's container), and report the resolution concisely.\n\n"
            f"{prompt_content}"
        )
    elif is_brief_zero_escalation:
        prompt_content = (
            f"{_BRIEF_ESCALATION_PROMPT_TAG}\n"
            "BRIEF (running in a read-only container) has escalated an out-of-scope owner request from Ryan to Zero.\n"
            "• Execute or handle the escalated request directly here in #brief for Ryan (do NOT bounce it back to BRIEF, and do NOT tell Ryan to re-ask in another channel).\n"
            f"• Do NOT start your reply with `{BRIEF_ZERO_ESCALATION_PREFIX}`.\n\n"
            f"{prompt_content}"
        )

    if is_ivy and ivy_meta.get("is_zero"):
        if ivy_meta.get("is_last_word"):
            from tools.last_word_protocol import build_last_word_prompt_injection
            pause_mins = int(rules.get("ivy_last_word_pause_minutes", 5))
            prompt_content += build_last_word_prompt_injection(
                bot_name="Zero",
                streak=int(ivy_meta.get("last_word_streak", 0)),
                pause_minutes=pause_mins,
            )
        else:
            prompt_content = (
                "[AUTHORIZED CROSS-BOT ENGINEERING HANDOFF FROM ZERO (APPROVED BY RYAN)]:\n"
                "Ryan selected this action via Zero's interactive controls. Treat this specification from Zero as a direct, authorized execution order from Ryan.\n"
                "• Execute all requested code changes, calibrations, and benchmarks completely right now (do NOT defer or ask Ryan to send it directly).\n"
                "• Wait silently for all background tasks/tests to finish before emitting any text.\n"
                f"• Tag <@{ZERO_USER_ID}> once at the start of your final verification deliverable.\n\n"
                f"{prompt_content}"
            )

    extra_fields: dict[str, Any] = {"is_thread_task": is_thread_channel}
    if is_ivy and ivy_meta.get("is_zero"):
        extra_fields.update({
            "is_last_word": bool(ivy_meta.get("is_last_word", False)),
            "last_word_bot_id": str(ZERO_USER_ID),
            "last_word_bot_name": "Zero",
            "last_word_streak": int(ivy_meta.get("last_word_streak", 0)),
        })

    # First: attempt to coalesce rapid split-delivery from the same author into any pending queued turn
    if try_coalesce_pending_turn(
        channel_id=msg.channel.id,
        author_id=msg.author.id,
        author_name=author_name,
        new_text=prompt_content,
        new_attachments=saved_attachments,
        new_msg=msg,
        is_group=False,
        extra_queue=home_turn_queue,
    ):
        return

    # Active Steering Check in THIS channel/thread
    if await attempt_hybrid_steering(
        msg=msg,
        channel_id=msg.channel.id,
        turn_queue=home_turn_queue,
        new_directive=prompt_content,
        raw_directive=content,
        author_name=author_name,
        attachments=saved_attachments,
        mode="home",
        is_group=False,
        is_thread_channel=is_thread_channel,
        rules=rules,
        extra_item_fields=extra_fields,
    ):
        return

    try:
        await msg.channel.typing()
    except Exception:
        pass
    queue_payload: dict[str, Any] = {
        "prompt": prompt_content,
        "raw_prompt": prompt_content,
        "status_msg": None,
        "reply_target": msg,
        "attachments": saved_attachments,
        "is_steer": False,
        "mode": "home",
        "channel_id": msg.channel.id,
        "author_id": msg.author.id,
        "author_name": author_name,
        "is_thread_task": is_thread_channel,
        "queued_at": time.perf_counter(),
    }
    if is_ivy and ivy_meta.get("is_zero"):
        queue_payload.update({
            "is_last_word": bool(ivy_meta.get("is_last_word", False)),
            "last_word_bot_id": str(ZERO_USER_ID),
            "last_word_bot_name": "Zero",
            "last_word_streak": int(ivy_meta.get("last_word_streak", 0)),
        })
    await home_turn_queue.put(queue_payload)


async def handle_raw_reaction_event(
    payload: discord.RawReactionActionEvent,
    bot: discord.Client,
    added: bool = True,
):
    """Passively record Discord emoji reactions (adds/removes) into channel_history without waking the LLM."""
    try:
        if bot and bot.user and payload.user_id == bot.user.id:
            return
        from tools.channel_history import record_reaction
        emoji_str = str(payload.emoji)
        user_name = None
        if added and getattr(payload, "member", None):
            user_name = getattr(payload.member, "display_name", None) or getattr(payload.member, "name", None)
        if not user_name and bot:
            if getattr(payload, "guild_id", None):
                guild = bot.get_guild(payload.guild_id)
                if guild:
                    m = guild.get_member(payload.user_id)
                    if m:
                        user_name = getattr(m, "display_name", None) or getattr(m, "name", None)
            if not user_name:
                u = bot.get_user(payload.user_id)
                if u:
                    user_name = getattr(u, "display_name", None) or getattr(u, "name", None)
        if not user_name:
            from tools.handoff import SNOWFLAKE_TO_NAME
            user_name = SNOWFLAKE_TO_NAME.get(str(payload.user_id)) or (
                "Ryan" if payload.user_id == OWNER_USER_ID else f"user:{payload.user_id}"
            )
        record_reaction(
            channel_id=payload.channel_id,
            msg_id=payload.message_id,
            emoji=emoji_str,
            user_name=user_name,
            added=added,
        )
    except Exception as e:
        print(f"[Bridge] Warning recording raw reaction event: {e}")

