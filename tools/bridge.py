#!/usr/bin/env python3
# ruff: noqa: ASYNC230, BLE001, EXE001, I001, PLR1722, PLW0602, RUF013, RUF100, S110, SIM102
"""
Zero Discord Bridge - Main Entrypoint & Bot Orchestrator
Decomposed into isolated, testable modules:
- bridge_formatting.py: Discord message formatting, cards, LaTeX & credential scrubbers.
- bridge_state.py: Session mappings, turn tracking, compaction detection & persistent queues.
- bridge_runner.py: Subprocess lifecycle, pseudo-terminal (PTY) engine & JSON stream parsing.
- bridge_scheduler.py: Persistent background scheduler & sidecar dispatchers.
- bridge_handlers.py: Discord bot event handlers, routing, thread workers & queues.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import discord
from discord import app_commands
from discord.ext import commands

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

BOT_BOOT_TIME = time.time()

def _handle_sigterm(signum, frame):
    print("[Bridge] Received SIGTERM, exiting gracefully for restart...")
    sys.exit(0)

signal.signal(signal.SIGTERM, _handle_sigterm)

from pathlib import Path

_RESOLVED_DIR = Path(__file__).resolve().parent


def _resolve_repo_root(
    resolved_dir: Path | str | None = None,
    opt_zero_workspace: Path | str = "/opt/zero/workspace",
) -> str:
    """Resolve the repository root for bridge imports, preferring /opt/zero/workspace for Ivy."""
    resolved_path = _RESOLVED_DIR if resolved_dir is None else Path(resolved_dir)
    if str(resolved_path) == "/app":
        role = os.getenv("AGENT_ROLE", "").strip().lower()
        channel_id = os.getenv("DISCORD_CHANNEL_ID", "").strip()
        opt_zero_path = Path(opt_zero_workspace)
        if (
            (role == "ivy" or channel_id == "1548196929308065893")
            and (opt_zero_path / "tools" / "bridge_state.py").exists()
        ):
            return str(opt_zero_path)
        return "/workspace"
    return str(resolved_path.parent)


_REPO_ROOT = _resolve_repo_root(_RESOLVED_DIR)
sys.path = [p for p in sys.path if p not in ("/workspace", "/workspace/tools", _REPO_ROOT)]
sys.path.insert(0, _REPO_ROOT)
if _REPO_ROOT != "/workspace" and str(_RESOLVED_DIR) == "/app" and "/workspace" not in sys.path:
    sys.path.append("/workspace")

# Re-exports for backward compatibility with existing tests and scripts
from tools.bridge_state import (  # noqa: F401
    DATA_DIR,
    ATTACHMENTS_DIR,
    CONFIG_FILE,
    IN_FLIGHT_FILE,
    RESTART_INTENT_FILE,
    QUEUE_FILE,
    EXT_QUEUE_FILE,
    SESSIONS_FILE,
    SESSION_METADATA_FILE,
    BEACON_FILE,
    BOT_STATUS_FILE,
    RUNTIME_RULES_FILE,
    TARGET_CHANNEL_ID,
    VAULT_CHANNEL_ID,
    OWNER_USER_ID,
    PersistentTurnQueue,
    get_active_model,
    set_active_model,
    get_channel_runtime_model,
    set_channel_runtime_model,
    get_runtime_rules,
    is_reload_intent,
    is_container_restart_intent,
    is_crab_cavern_silenced,
    is_home_channel,
    is_vulcan_agent,
    is_ivy_agent,
    get_active_agent_role,
    get_home_session_key,
    get_primary_channel_id,
    get_role_sidecar_jobs,
    parse_silence_until,
    sync_credentials,
    clear_channel_session_id,
    PT_TZ,
)
from tools.bridge_formatting import (  # noqa: F401
    format_command_preview,
    convert_markdown_tables,
    format_for_discord,
    extract_agent_response,
    chunk_text,
    convert_markdown_to_mobile_html,
    scrub_credentials,
    clean_discord_latex,
    generate_concise_thread_title,
    parse_interactive_choices,
)
from tools.bridge_runner import (  # noqa: F401
    find_new_artifacts,
    execute_agy_turn,
    channel_active_procs,
    steering_channels,
    reset_session_keys,
    thread_active_tasks,
)
from tools.bridge_handlers import (  # noqa: F401
    ChoiceButton,
    QuickChoiceView,
    apply_bot_presence,
    execute_bridge_reload,
    execute_container_restart,
    is_bridge_busy,
    warm_channel_history,
    handle_button_choice,
    handle_brief_fyi_button_interaction,
    handle_brief_next_step_button_interaction,
    run_thread_turn_worker,
    queue_worker,
    external_queue_worker,
    handle_on_ready,
    handle_message,
    handle_raw_reaction_event,
)
from tools.bridge_commands import ON_DEMAND_TRIGGERS, _clear_reload_flags  # noqa: F401
from tools.bridge_scheduler import (  # noqa: F401
    BridgeScheduler,
    dispatch_scheduled_prompt,
)

TOKEN = os.getenv("DISCORD_BOT_TOKEN")
ACTIVE_MODEL = get_active_model()

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="/", intents=intents)

# Persistent Queues
home_turn_queue = PersistentTurnQueue(QUEUE_FILE)
turn_queue = home_turn_queue  # alias for backward compatibility
ext_turn_queue = PersistentTurnQueue(EXT_QUEUE_FILE)

queue_worker_task = None
ext_queue_worker_task = None
pulse_bridge_task = None
seerr_watcher_task = None
scheduler = None


def _get_default_agent_display_name() -> str:
    """Resolve the default display name ('Zero', 'Vulcan', or 'Ivy') for the active role."""
    role = get_active_agent_role()
    if role == "vulcan":
        return "Vulcan"
    if role == "ivy":
        return "Ivy"
    return "Zero"


def _get_active_model():
    global ACTIVE_MODEL
    return ACTIVE_MODEL


def _set_active_model(model_name: str):
    global ACTIVE_MODEL
    ACTIVE_MODEL = model_name
    set_active_model(model_name)


async def _execute_reload(*args, **kwargs):
    target_channel = kwargs.pop("channel", None)
    initiator = kwargs.pop("initiator", "user")
    force = kwargs.pop("force", True)
    reason = kwargs.pop("reason", "Manual in-place bridge reload requested")
    announce = kwargs.pop("announce", True)

    if args:
        # If first arg is a discord Client/Bot instance, target channel is second arg
        if isinstance(args[0], (discord.Client, discord.AutoShardedClient)):
            if len(args) > 1:
                target_channel = args[1]
        else:
            target_channel = args[0]
            if len(args) > 1 and "initiator" not in kwargs:
                initiator = args[1]

    await execute_bridge_reload(
        bot,
        channel=target_channel,
        initiator=str(initiator),
        force=force,
        reason=str(reason),
        announce=announce,
    )


async def _apply_presence(custom_activity: str = None, status_override: str = None):
    await apply_bot_presence(bot, custom_activity=custom_activity, status_override=status_override)


async def _button_choice_callback(choice_text: str, interaction: discord.Interaction):
    await handle_button_choice(choice_text, interaction, turn_queue=home_turn_queue, reload_fn=_execute_reload)


def _is_busy() -> list[str]:
    return is_bridge_busy(home_turn_queue, ext_turn_queue)


_DISPATCHED_DECISION_WAKES: dict[str, float] = {}
_DECISION_WAKE_DEDUP_CAP = 2048


async def _dispatch_decision_edit_wake(
    wake_prompt: str,
    channel_id: int | None,
    decision_id: str,
) -> None:
    """Dispatch a deduplicated agent wake turn after a plain-English Decision Card edit."""
    if not str(wake_prompt or "").strip():
        return
    dedup_key = f"dec-wake-edit-{decision_id}"
    if dedup_key in _DISPATCHED_DECISION_WAKES:
        return
    while len(_DISPATCHED_DECISION_WAKES) >= _DECISION_WAKE_DEDUP_CAP and _DISPATCHED_DECISION_WAKES:
        _DISPATCHED_DECISION_WAKES.pop(next(iter(_DISPATCHED_DECISION_WAKES)), None)
    _DISPATCHED_DECISION_WAKES[dedup_key] = time.time()
    try:
        await _dispatch_scheduled(
            prompt=wake_prompt,
            job_name=f"Decision Card Edit Launch ({decision_id})",
            channel_id=int(channel_id) if channel_id is not None else None,
            job_id=dedup_key,
        )
    except Exception as wake_err:
        _DISPATCHED_DECISION_WAKES.pop(dedup_key, None)
        print(f"[Bridge] Error dispatching edit wake for Decision Card {decision_id}: {wake_err}")


async def _dispatch_scheduled(
    prompt: str,
    job_name: str = "Sidecar",
    channel_id: int | None = None,
    job_id: str | None = None,
    timeout: float | None = None,
    interval_seconds: float | None = None,
):
    if job_id and str(job_id).startswith("dec-wake-"):
        if not bot or not home_turn_queue:
            return
        default_target_cid = get_primary_channel_id()
        target_cid = int(channel_id or default_target_cid)
        try:
            ch = bot.get_channel(target_cid) or await bot.fetch_channel(target_cid)
        except Exception as e:
            print(f"[Bridge] Could not fetch channel {target_cid} for decision wake {job_id}: {e}")
            return
        if not ch:
            print(f"[Bridge] Could not fetch channel {target_cid} for decision wake {job_id}")
            return
        mode = (
            "home"
            if (
                target_cid == default_target_cid
                or target_cid == TARGET_CHANNEL_ID
                or is_home_channel(ch)
                or is_home_channel(target_cid)
            )
            else "external"
        )
        await home_turn_queue.put({
            "prompt": prompt,
            "status_msg": None,
            "reply_target": ch,
            "attachments": [],
            "is_steer": False,
            "mode": mode,
            "channel_id": target_cid,
            "model_override": None,
            "job_id": job_id,
        })
        return
    await dispatch_scheduled_prompt(
        prompt=prompt,
        job_name=job_name,
        bot=bot,
        turn_queue=home_turn_queue,
        apply_presence_fn=_apply_presence,
        quick_choice_view_cls=QuickChoiceView,
        button_choice_fn=_button_choice_callback,
        channel_id=channel_id,
        job_id=job_id,
        timeout=timeout,
        interval_seconds=interval_seconds,
    )


def _start_queue_workers():
    global queue_worker_task, ext_queue_worker_task, pulse_bridge_task, seerr_watcher_task
    if queue_worker_task is None or queue_worker_task.done():
        queue_worker_task = asyncio.create_task(
            queue_worker(
                home_turn_queue=home_turn_queue,
                bot=bot,
                presence_fn=_apply_presence,
                button_choice_fn=_button_choice_callback,
                quick_choice_view_cls=QuickChoiceView,
                reload_fn=_execute_reload,
                ext_turn_queue=ext_turn_queue,
            )
        )
    if ext_queue_worker_task is None or ext_queue_worker_task.done():
        ext_queue_worker_task = asyncio.create_task(
            external_queue_worker(
                ext_turn_queue=ext_turn_queue,
                bot=bot,
                presence_fn=_apply_presence,
                button_choice_fn=_button_choice_callback,
                quick_choice_view_cls=QuickChoiceView,
                reload_fn=_execute_reload,
                home_turn_queue=home_turn_queue,
            )
        )
    if pulse_bridge_task is None or pulse_bridge_task.done():
        try:
            from tools.bridge_pulse import pulse_bridge_loop
            pulse_bridge_task = asyncio.create_task(pulse_bridge_loop(bot))
        except Exception as pe:
            print(f"[Bridge] Warning initializing PULSE bridge loop: {pe}")
    if seerr_watcher_task is None or seerr_watcher_task.done():
        try:
            from tools.bridge_seerr_watcher import seerr_watcher_loop
            seerr_watcher_task = asyncio.create_task(seerr_watcher_loop(bot))
        except Exception as se:
            print(f"[Bridge] Warning initializing Seerr fast watcher loop: {se}")


async def _start_scheduler():
    global scheduler
    if scheduler is None:
        scheduler = BridgeScheduler(
            dispatch_fn=_dispatch_scheduled,
            bot=bot,
            is_busy_fn=_is_busy,
            reload_fn=_execute_reload,
            presence_fn=_apply_presence,
            quick_choice_view_cls=QuickChoiceView,
            button_choice_fn=_button_choice_callback,
        )
        await scheduler.start()
        print("[Antigravity] Persistent JSON bridge scheduler initialized.")


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"[Bridge] Successfully synced {len(synced)} slash commands with Discord.")
    except Exception as se:
        print(f"[Bridge] Warning syncing application command tree: {se}")

    await handle_on_ready(
        bot=bot,
        turn_queue=home_turn_queue,
        ext_turn_queue=ext_turn_queue,
        start_workers_fn=_start_queue_workers,
        start_scheduler_fn=_start_scheduler,
        presence_fn=_apply_presence,
        reload_fn=_execute_reload,
    )


# --------------------------------------------------------------------------
# Discord Slash Commands (Application Commands)
# --------------------------------------------------------------------------

def _is_interaction_in_home_channel(interaction: discord.Interaction) -> bool:
    """Resolve whether an interaction originated in a Home operations channel."""
    ch = getattr(interaction, "channel", None)
    if ch is not None and isinstance(getattr(ch, "id", None), int):
        return bool(is_home_channel(ch))
    return bool(is_home_channel(getattr(interaction, "channel_id", None)))


def _check_slash_authorized(interaction: discord.Interaction, require_home: bool = False) -> tuple[bool, str]:
    """Verify slash command caller is OWNER_USER_ID and optionally in a Home channel."""
    user = getattr(interaction, "user", None)
    if getattr(user, "id", None) != OWNER_USER_ID:
        return False, "🔒 Unauthorized: this command is restricted to the bot owner."
    if require_home and not _is_interaction_in_home_channel(interaction):
        return False, "🔒 Unauthorized: this command is restricted to Home operations channels."
    return True, ""


async def _send_ephemeral_denial(interaction: discord.Interaction, message: str):
    """Reply ephemerally with an authorization error without mutating Discord state."""
    try:
        is_done = interaction.response.is_done()
        if asyncio.iscoroutine(is_done):
            is_done = await is_done
        if is_done is True:
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception as e:
        print(f"[Bridge] Warning sending ephemeral auth denial: {e}")


@bot.tree.command(name="new", description=f"Start a new threaded conversation with {_get_default_agent_display_name()}")
@app_commands.describe(prompt="Initial prompt or task for the new thread (optional)")
async def slash_new(interaction: discord.Interaction, prompt: str = ""):
    """Spawn a new thread and begin a fresh conversation session."""
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    clean_prompt = prompt.strip()
    task_title = generate_concise_thread_title(clean_prompt) if clean_prompt else "New Conversation"

    ch = interaction.channel
    is_home = _is_interaction_in_home_channel(interaction)
    selected_queue = home_turn_queue if is_home else ext_turn_queue
    mode = "home" if is_home else "external"

    if isinstance(ch, discord.Thread):
        clear_channel_session_id(ch.id, mode)
        reset_session_keys.discard(str(ch.id))
        if clean_prompt:
            await interaction.followup.send(f"🔄 Reset session for this thread. Starting task: **{clean_prompt}**")
            await selected_queue.put({
                "prompt": clean_prompt,
                "status_msg": None,
                "reply_target": ch,
                "attachments": [],
                "is_steer": False,
                "mode": mode,
                "channel_id": ch.id,
                "is_thread_task": True,
                "queued_at": time.perf_counter(),
            })
        else:
            await interaction.followup.send("🔄 Reset session for this thread. Send your next message to start fresh.")
        return

    try:
        if clean_prompt:
            resp = await interaction.followup.send(f"🧵 Starting new thread for: **{clean_prompt}**...")
        else:
            resp = await interaction.followup.send("🧵 Starting new threaded conversation...")

        thread = await resp.create_thread(name=f"🧵 {task_title}", auto_archive_duration=1440)
        await resp.edit(content=f"🧵 *Spawned new conversation thread:* {thread.mention} *(#{getattr(ch, 'name', 'chat')} remains free for other tasks)*")

        clear_channel_session_id(thread.id, mode)

        if clean_prompt:
            await selected_queue.put({
                "prompt": clean_prompt,
                "status_msg": None,
                "reply_target": thread,
                "attachments": [],
                "is_steer": False,
                "mode": mode,
                "channel_id": thread.id,
                "is_thread_task": True,
                "queued_at": time.perf_counter(),
            })
        else:
            await thread.send("👋 Started a fresh conversation thread. What would you like to work on?")
    except Exception as e:
        print(f"[Bridge] Error creating slash command thread: {e}")
        await interaction.followup.send(f"⚠️ Failed to create thread: {e}")


@bot.tree.command(name="reset", description="Reset the conversation session for the current channel or thread")
async def slash_reset(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    ch_id = interaction.channel_id
    is_home = _is_interaction_in_home_channel(interaction)
    mode = "home" if is_home else "external"
    clear_channel_session_id(ch_id, mode)
    sess_key = get_home_session_key() if (ch_id == TARGET_CHANNEL_ID) else str(ch_id)
    reset_session_keys.discard(sess_key)
    try:
        bd = sys.modules.get("tools.bridge_daemons")
        dm = getattr(bd, "daemon_manager", None)
        if dm and dm.is_dedicated_channel(ch_id):
            await dm.recycle_worker(ch_id, new_conv_id=None)
    except Exception as de:
        print(f"[SlashReset] Error recycling worker on reset: {de}")
    await interaction.followup.send("🔄 Conversation session reset for this channel/thread. Your next message will start a fresh session.")


@bot.tree.command(name="model", description="View or switch the active AI model")
@app_commands.describe(model_name="Model name, alias (neon, hydrogen, sonnet, opus), or 'reset' to revert channel default")
async def slash_model(interaction: discord.Interaction, model_name: str = ""):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    from tools.bridge_models import (
        format_channel_model_status_line,
        get_channel_model_override,
        get_fallback_model,
        list_available_models,
        normalize_channel_id,
        resolve_effective_channel_model,
        resolve_model,
        set_fallback_model,
    )

    global_model = _get_active_model()
    raw_cid = getattr(interaction, "channel_id", None)
    raw_ch = getattr(interaction, "channel", None)
    raw_cname = getattr(raw_ch, "name", None) if raw_ch is not None else None
    valid_cid = normalize_channel_id(raw_cid)
    safe_cname = raw_cname if isinstance(raw_cname, str) else None

    target_m = model_name.strip() if model_name else ""
    if target_m.lower() in ("reset", "default"):
        if valid_cid is not None:
            set_channel_runtime_model(valid_cid, None)
        try:
            bd = sys.modules.get("tools.bridge_daemons")
            dm = getattr(bd, "daemon_manager", None)
            if dm:
                await dm.recycle_all()
        except Exception as de:
            print(f"[SlashModel] Error recycling workers: {de}")
        reverted_model = get_channel_model_override(valid_cid, safe_cname) or global_model
        await interaction.followup.send(
            f"🔄 Cleared channel model override; reverted to **`{reverted_model}`** and recycled persistent workers."
        )
        return

    available = await asyncio.to_thread(list_available_models, True)
    fallback = get_fallback_model(available) if available else None

    if not target_m:
        effective_model, source, tier_pin = resolve_effective_channel_model(
            valid_cid,
            safe_cname,
            global_model=global_model,
        )
        help_lines = [
            format_channel_model_status_line(effective_model, source, tier_pin, global_model),
            f"🛟 **Fallback Model:** `{fallback or 'unavailable'}`",
            "",
        ]
        if available:
            help_lines.append("**Available Models (live from the CLI):**")
            help_lines.extend(f"- `{mid}` ({label})" for mid, label in available.items())
            help_lines.append("")
            help_lines.append("*Shortcuts:* `neon`, `neon-med`, `neon-low`, `neon-xhigh`, `hydrogen`, `hydrogen-med`, `hydrogen-low`, `hydrogen-xhigh`, `carbon`, `carbon-med`, `carbon-low`, `flash`, `sonnet`, `sonnet-medium`, `opus`")
        else:
            help_lines.append("⚠️ Could not fetch the live model list from the CLI. Try again in a moment.")
        help_lines.append("*Switch with:* `/model <name>` | *Reset channel:* `/model reset` | *Set fallback with:* `/model fallback <name>`")
        await interaction.followup.send("\n".join(help_lines))
        return

    if not available:
        await interaction.followup.send("⚠️ Couldn't fetch the live model list from the CLI, so the model was not changed. Try again in a moment.")
        return

    is_fallback_cmd = target_m.lower().split()[0] == "fallback"
    name = target_m.split(maxsplit=1)[1].strip() if is_fallback_cmd and len(target_m.split(maxsplit=1)) > 1 else ("" if is_fallback_cmd else target_m)
    if is_fallback_cmd and not name:
        await interaction.followup.send(f"🛟 Fallback model is `{get_fallback_model(available)}`. Set it with `/model fallback <name>`.")
        return

    from tools.bridge_commands import MODEL_ALIASES
    resolved = resolve_model(MODEL_ALIASES.get(name.lower(), name), available)
    if not resolved:
        valid = ", ".join(f"`{m}`" for m in available)
        await interaction.followup.send(f"❌ `{name}` isn't a model the CLI knows. Valid models: {valid}")
        return

    if is_fallback_cmd:
        set_fallback_model(resolved)
        await interaction.followup.send(f"🛟 Fallback model set to **`{resolved}`**. It is used (with a notice in chat) whenever the active model is unavailable.")
        return

    if valid_cid is not None:
        set_channel_runtime_model(valid_cid, resolved)
    _set_active_model(resolved)
    try:
        bd = sys.modules.get("tools.bridge_daemons")
        dm = getattr(bd, "daemon_manager", None)
        if dm:
            await dm.recycle_all()
    except Exception as de:
        print(f"[SlashModel] Error recycling workers: {de}")
    await interaction.followup.send(f"🔄 Switched active model to **`{resolved}`** and recycled persistent workers.")


@slash_model.autocomplete("model_name")
async def slash_model_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    from tools.bridge_models import CACHE_TTL_SECONDS, _read_cache, list_available_models
    cache = _read_cache()
    available = cache["models"] if cache and isinstance(cache.get("models"), dict) else {}
    # Trigger non-blocking background cache refresh if stale or missing so autocomplete returns in <5ms
    if not cache or (time.time() - cache.get("fetched_at", 0)) >= CACHE_TTL_SECONDS:
        asyncio.create_task(asyncio.to_thread(list_available_models, False))

    choices: list[app_commands.Choice[str]] = []
    shortcuts = [
        ("neon (Gemini 4 Neon High)", "neon"),
        ("neon-med (Gemini 4 Neon Medium)", "neon-med"),
        ("neon-low (Gemini 4 Neon Low)", "neon-low"),
        ("neon-xhigh (Gemini 4 Neon XHigh)", "neon-xhigh"),
        ("hydrogen (Gemini 4 Hydrogen High)", "hydrogen"),
        ("hydrogen-med (Gemini 4 Hydrogen Medium)", "hydrogen-med"),
        ("hydrogen-low (Gemini 4 Hydrogen Low)", "hydrogen-low"),
        ("hydrogen-xhigh (Gemini 4 Hydrogen XHigh)", "hydrogen-xhigh"),
        ("carbon (Gemini 4 Carbon High)", "carbon"),
        ("carbon-med (Gemini 4 Carbon Medium)", "carbon-med"),
        ("carbon-low (Gemini 4 Carbon Low)", "carbon-low"),
        ("flash (Gemini 4 Hydrogen High)", "flash"),
        ("sonnet (Claude Sonnet 5.5 High)", "sonnet"),
        ("sonnet-medium (Claude Sonnet 5.5 Medium)", "sonnet-medium"),
        ("opus (Claude Opus 5.5 High)", "opus"),
        ("reset (Revert channel to default tier pin)", "reset"),
    ]
    cur = current.lower().strip()
    for label, val in shortcuts:
        if not cur or cur in label.lower() or cur in val.lower():
            choices.append(app_commands.Choice(name=label[:100], value=val))
    if available:
        for mid, label in available.items():
            if not cur or cur in mid.lower() or cur in label.lower():
                if not any(c.value == mid for c in choices):
                    choices.append(app_commands.Choice(name=f"{mid} ({label})"[:100], value=mid))
    return choices[:25]


@bot.tree.command(name="quota", description="Check Gemini quota progress card, poll live usage, or send daily context digest")
@app_commands.describe(action="card (default), poll, attribution, or email-digest")
async def slash_quota(interaction: discord.Interaction, action: str = "card"):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    act = action.lower().strip()
    if act in ("poll", "poller", "quota_poller"):
        from tools.quota_poller import format_quota_status_text, get_latest_quota, run_quota_poller
        ok, rep, _ = await asyncio.to_thread(run_quota_poller, False, False)
        latest = await asyncio.to_thread(get_latest_quota)
        status_txt = format_quota_status_text(latest)
        reply_txt = f"{rep}\n\n{status_txt}" if rep else status_txt
        await interaction.followup.send(reply_txt)
        return
    if act in ("attribution", "attr"):
        from tools.quota_poller import format_attribution_text, get_quota_attribution
        attr = await asyncio.to_thread(get_quota_attribution, 24.0)
        await interaction.followup.send(format_attribution_text(attr))
        return
    if act in ("email-digest", "context_digest", "digest"):
        from tools.gemini_context_digest import run_daily_context_digest
        ok, rep, _ = await asyncio.to_thread(run_daily_context_digest)
        await interaction.followup.send(f"📨 {rep}" if ok else rep)
        return

    from tools.quota_card import build_quota_card
    ok, card, _ = await asyncio.to_thread(build_quota_card)
    await interaction.followup.send(card)


@slash_quota.autocomplete("action")
async def slash_quota_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    options = [
        ("card (Weekly Gemini Quota Progress Bar Card)", "card"),
        ("poll (Poll Live Ground-Truth Quota Snapshot)", "poll"),
        ("attribution (24h Token & Quota Attribution Breakdown)", "attribution"),
        ("email-digest (Send Zero & Ivy Daily Context Digest Email)", "email-digest"),
    ]
    cur = current.lower().strip()
    return [app_commands.Choice(name=label, value=val) for label, val in options if not cur or cur in label.lower() or cur in val.lower()]


@bot.tree.command(
    name="reload",
    description=f"Reload {_get_default_agent_display_name()} bridge in-place or restart the Docker container",
)
@app_commands.describe(mode="in-place (fast execv reload), all (Zero, Vulcan & Ivy + BRIEF), or container (full Docker restart)")
async def slash_reload(interaction: discord.Interaction, mode: str = "in-place"):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    initiator_name = interaction.user.display_name or interaction.user.name
    default_agent = _get_default_agent_display_name()
    agent_name = os.getenv("AGENT_NAME", default_agent).strip() or default_agent
    m = mode.lower().strip()
    if m in ("container", "docker"):
        await interaction.followup.send(f"🔄 Dispatching full {agent_name} Docker container restart on Host 2...")
        await execute_container_restart(interaction.channel, initiator=initiator_name, reason="Slash command /reload container")
        return

    if m == "all":
        from tools.bridge_commands import mark_reload_request_applied, queue_bridge_reload_request

        current_role = get_active_agent_role()
        peers = [r for r in ("zero", "vulcan", "ivy") if r != current_role]
        peer_labels = ", ".join(r.title() for r in peers)
        queued_ok = False
        req_id = None
        custom_data_dir = DATA_DIR if Path(DATA_DIR) != Path("/workspace/data") else None
        try:
            q_kwargs = {
                "reason": f"Slash command /reload all from {initiator_name}",
                "initiator": initiator_name,
            }
            if custom_data_dir is not None:
                q_kwargs["data_dir"] = custom_data_dir
            q_res = queue_bridge_reload_request(["zero", "vulcan", "ivy"], **q_kwargs)
            queued_ok = bool(isinstance(q_res, dict) and q_res.get("queued"))
            req_id = q_res.get("request_id") if isinstance(q_res, dict) else None
        except Exception as q_err:
            print(f"[Bridge] Warning queueing /reload all ledger request on {current_role}: {q_err}")

        brief_queued_ok = False
        try:
            from tools.brief.daemon import queue_brief_reload_request

            b_res = queue_brief_reload_request(
                ["gate", "reader"],
                reason=f"Slash command /reload all from {initiator_name}",
                initiator=initiator_name,
                state_dir=Path(DATA_DIR) / "brief",
            )
            brief_queued_ok = bool(isinstance(b_res, dict) and b_res.get("queued"))
        except Exception as b_err:
            print(f"[Bridge] Warning queueing /reload all BRIEF ledger request on {current_role}: {b_err}")

        if req_id:
            try:
                m_kwargs = {"auto": False}
                if custom_data_dir is not None:
                    m_kwargs["data_dir"] = custom_data_dir
                mark_reload_request_applied(current_role, str(req_id), **m_kwargs)
            except Exception as m_err:
                print(f"[Bridge] Warning marking /reload all request applied on {current_role}: {m_err}")

        if queued_ok:
            brief_suffix = " & BRIEF (Gate, Reader)" if brief_queued_ok else ""
            await interaction.followup.send(
                f"🔄 Reloading {agent_name} bridge in-place and queued idle-gated reloads for {peer_labels}{brief_suffix}..."
            )
        else:
            brief_suffix = " (queued BRIEF Gate & Reader)" if brief_queued_ok else ""
            await interaction.followup.send(
                f"🔄 Reloading {agent_name} bridge in-place (shared reload ledger unavailable/read-only from {agent_name}; peer agents {peer_labels} were not queued){brief_suffix}..."
            )
        await _execute_reload(
            channel=interaction.channel,
            initiator=initiator_name,
            force=True,
            reason="Slash command /reload all",
            announce=False,
        )
        return

    await interaction.followup.send(f"🔄 Reloading {agent_name} bridge in-place...")
    await _execute_reload(channel=interaction.channel, initiator=initiator_name, force=True, reason="Slash command /reload in-place", announce=False)


@slash_reload.autocomplete("mode")
async def slash_reload_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    options = [
        ("in-place (Fast zero-downtime process execv reload)", "in-place"),
        ("all (Idle-gated in-place reload of Zero, Vulcan & Ivy + BRIEF together)", "all"),
        ("container (Full Docker container restart on Host 2)", "container"),
    ]
    cur = current.lower().strip()
    return [app_commands.Choice(name=label, value=val) for label, val in options if not cur or cur in label.lower() or cur in val.lower()]


@bot.tree.command(name="crab", description="Manage Crab Cavern silence state, peer bot cooldowns, Agora trading, and BananaWatcher")
@app_commands.describe(
    action="Action to perform (status, silence, unsilence, pause-bot, unpause-bot, halt-agora, resume-agora, bananawatcher-status)",
    target="Optional target bot name (for pause-bot/unpause-bot) or silence duration (e.g. 6h, tomorrow 8am)",
    duration_mins="Optional pause duration in minutes (default: 3)"
)
async def slash_crab(interaction: discord.Interaction, action: str = "status", target: str = "", duration_mins: int = 3):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    act = action.lower().strip()
    initiator_name = interaction.user.display_name or interaction.user.name

    if act == "status":
        silenced, reason = is_crab_cavern_silenced()
        if silenced:
            await interaction.followup.send(f"🔇 **Crab Cavern Status:** {reason}")
        else:
            await interaction.followup.send("🔊 **Crab Cavern Status:** Active (not silenced).")
        return

    if act == "silence":
        rules_data = {}
        if RUNTIME_RULES_FILE.exists():
            with open(RUNTIME_RULES_FILE) as rf:
                rules_data = json.load(rf)
        try:
            until_dt = parse_silence_until(target.strip() or None)
        except Exception:
            await interaction.followup.send("⚠️ Couldn't parse duration. Try `6h`, `tomorrow 8am`, or `2026-10-19 20:00`.")
            return
        rules_data["crab_cavern_silenced_until"] = until_dt.isoformat()
        rules_data["crab_cavern_silence_reason"] = f"Slash command /crab silence from {initiator_name}"
        with open(RUNTIME_RULES_FILE, "w") as rf:
            json.dump(rules_data, rf, indent=2)
        await interaction.followup.send(f"🔇 Crab Cavern silenced across all posts and dispatches until **{until_dt.strftime('%A, %b %d, %Y, %I:%M %p')} PT**.")
        return

    if act == "unsilence":
        rules_data = {}
        if RUNTIME_RULES_FILE.exists():
            with open(RUNTIME_RULES_FILE) as rf:
                rules_data = json.load(rf)
        rules_data.pop("crab_cavern_silenced_until", None)
        rules_data.pop("crab_cavern_silence_reason", None)
        with open(RUNTIME_RULES_FILE, "w") as rf:
            json.dump(rules_data, rf, indent=2)
        await interaction.followup.send("🔊 Crab Cavern unsilenced. Responses and dispatches resumed.")
        return

    if act == "pause-bot":
        bot_target = target.strip() or "Amos"
        from tools.last_word_protocol import pause_bot
        rec = pause_bot(
            channel_id=1534452820995080192,
            bot_id=bot_target if bot_target.isdigit() else None,
            bot_name=bot_target if not bot_target.isdigit() else None,
            duration_seconds=max(1, duration_mins) * 60.0,
            reason=f"Slash command /crab pause-bot from {initiator_name}",
        )
        await interaction.followup.send(f"⏸️ Responses to **{rec.get('bot_name', bot_target)}** in <#1534452820995080192> paused for {duration_mins} minutes (until {rec.get('pause_until_pt')}).")
        return

    if act == "unpause-bot":
        bot_target = target.strip() or "Amos"
        from tools.last_word_protocol import unpause_bot
        removed = unpause_bot(1534452820995080192, bot_target)
        if removed:
            await interaction.followup.send(f"▶️ Responses to **{bot_target}** in <#1534452820995080192> resumed.")
        else:
            await interaction.followup.send(f"ℹ️ **{bot_target}** was not currently paused in <#1534452820995080192>.")
        return

    if act in ("halt-agora", "halt"):
        from tools.agora_kill_switch import trigger_kill_switch
        res = trigger_kill_switch(initiator=initiator_name, action="halt", channel_id=interaction.channel_id)
        await interaction.followup.send(res["message"])
        return

    if act in ("resume-agora", "resume"):
        from tools.agora_kill_switch import trigger_kill_switch
        res = trigger_kill_switch(initiator=initiator_name, action="resume", channel_id=interaction.channel_id)
        await interaction.followup.send(res["message"])
        return

    if act.startswith("bananawatcher"):
        from tools.banana_watcher import get_daemon_status, load_state, start_daemon, stop_daemon
        if act == "bananawatcher-start":
            st = get_daemon_status()
            if st["running"]:
                await interaction.followup.send(f"🍌 **BananaWatcher** is already running with PID `{st['pid']}`.")
            else:
                res = start_daemon()
                await interaction.followup.send(f"🚀 Started **BananaWatcher** daemon (PID: `{res.get('pid')}`).")
            return
        if act == "bananawatcher-stop":
            st = get_daemon_status()
            if not st["running"]:
                await interaction.followup.send("ℹ️ **BananaWatcher** is not currently running.")
            else:
                stop_daemon()
                await interaction.followup.send(f"🛑 Stopped **BananaWatcher** (PID `{st['pid']}`).")
            return
        st = get_daemon_status()
        state = load_state()
        last_check_str = f"{int(time.time() - state['last_check_ts'])}s ago" if state.get("last_check_ts") else "Never"
        await interaction.followup.send(
            f"🍌 **BananaWatcher Status:**\n"
            f"- **Daemon Running:** `{st['running']}` (PID: `{st['pid']}`)\n"
            f"- **Channel:** <#1534436119888793750> (`#the-banana-stand`)\n"
            f"- **Last Evaluation:** `{last_check_str}`\n"
            f"- **Tracked Stalls:** {len(state.get('nudged_stalls', {}))} | **Handoffs:** {len(state.get('nudged_handoffs', {}))}"
        )
        return

    await interaction.followup.send(f"⚠️ Unknown `/crab` action `{action}`. Choose `status`, `silence`, `unsilence`, `pause-bot`, `unpause-bot`, `halt-agora`, `resume-agora`, or `bananawatcher-status`.")


@slash_crab.autocomplete("action")
async def slash_crab_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    options = [
        ("status (Check Crab Cavern Silence Status)", "status"),
        ("silence (Silence Crab Cavern Posts & Dispatches)", "silence"),
        ("unsilence (Resume Crab Cavern Posts & Dispatches)", "unsilence"),
        ("pause-bot (Pause Responses to a Peer Bot in #lounge)", "pause-bot"),
        ("unpause-bot (Resume Responses to a Peer Bot in #lounge)", "unpause-bot"),
        ("halt-agora (Emergency Halt Station Agora Trading)", "halt-agora"),
        ("resume-agora (Resume Station Agora Trading)", "resume-agora"),
        ("bananawatcher-status (Check BananaWatcher Daemon Status)", "bananawatcher-status"),
        ("bananawatcher-start (Start BananaWatcher Daemon)", "bananawatcher-start"),
        ("bananawatcher-stop (Stop BananaWatcher Daemon)", "bananawatcher-stop"),
    ]
    cur = current.lower().strip()
    return [app_commands.Choice(name=label, value=val) for label, val in options if not cur or cur in label.lower() or cur in val.lower()]


@bot.tree.command(name="run", description="Run an on-demand role sidecar or operational task")
@app_commands.describe(job="Sidecar or operational job to run (defaults to 'list')")
async def slash_run(interaction: discord.Interaction, job: str = "list"):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    clean_job = job.strip().lower().lstrip("!/") or "list"
    active_role = get_active_agent_role()
    role_jobs = get_role_sidecar_jobs(active_role)

    if clean_job == "list":
        lines = [f"📋 **Registered `/run` sidecar jobs (`{active_role}`):**"]
        for name, entry in role_jobs.items():
            lines.append(f"- `{name}` — {entry['description']} (timeout `{entry['timeout']}s`)")
        if active_role == "zero":
            lines.append(f"- *Plus {len(ON_DEMAND_TRIGGERS)} Zero prompt triggers (use `/run` autocomplete to browse).*")
        await interaction.followup.send("\n".join(lines)[:1980])
        return

    if clean_job in role_jobs:
        entry = role_jobs[clean_job]
        cmd = list(entry["cmd"])
        timeout_sec = int(entry.get("timeout", 180) or 180)
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout_sec,
            )
        except TimeoutError:
            if proc is not None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            await interaction.followup.send(
                f"⏱️ **`/run {clean_job}`** timed out after `{timeout_sec}s` and was terminated."
            )
            return
        except Exception as e:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            await interaction.followup.send(f"⚠️ Error running sidecar `{clean_job}`: {e}")
            return

        stdout_text = (stdout_bytes or b"").decode("utf-8", errors="replace").strip()
        stderr_text = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
        out = stdout_text or stderr_text or f"Completed `{clean_job}` (exit={proc.returncode})."
        out = scrub_credentials(out).replace("```", "`\u200b``")
        header = f"⚙️ **`/run {clean_job}`** (exit `{proc.returncode}`):\n```text\n"
        footer = "\n```"
        max_body = max(100, 1980 - len(header) - len(footer))
        if len(out) > max_body:
            trunc_marker = "\n... [truncated]"
            out = out[: max(0, max_body - len(trunc_marker))] + trunc_marker
        await interaction.followup.send(f"{header}{out}{footer}")
        return

    cmd_key = f"/{clean_job}"
    if active_role == "zero" and cmd_key in ON_DEMAND_TRIGGERS:
        if cmd_key in ("/kalshi", "/kalshi_review", "/kalshi_audit", "/kalshi_sprint"):
            if interaction.channel_id != VAULT_CHANNEL_ID:
                await interaction.followup.send(f"🔒 *Kalshi quant trading operations and sidecars exclusively operate in <#{VAULT_CHANNEL_ID}>.*")
                return

        prompt_text = ON_DEMAND_TRIGGERS[cmd_key]
        turn_mode = "home" if _is_interaction_in_home_channel(interaction) else "external"
        resp_msg = await interaction.followup.send(f"🚀 **Triggered `/run {clean_job}`** — queuing execution...")
        await home_turn_queue.put({
            "prompt": prompt_text,
            "status_msg": None,
            "reply_target": resp_msg or interaction.channel,
            "attachments": [],
            "is_steer": False,
            "mode": turn_mode,
            "channel_id": interaction.channel_id,
            "queued_at": time.perf_counter(),
        })
        return

    valid_items = list(role_jobs.keys())
    if active_role == "zero":
        for k in sorted(ON_DEMAND_TRIGGERS.keys()):
            name = k.lstrip("/")
            if name not in role_jobs:
                valid_items.append(name)
    valid_jobs = ", ".join(f"`{name}`" for name in valid_items[:25])
    suffix = "..." if len(valid_items) > 25 else ""
    await interaction.followup.send(
        f"❌ Unknown job `{clean_job}` for role `{active_role}`. Try one of: {valid_jobs}{suffix}"
    )


@slash_run.autocomplete("job")
async def slash_run_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    cur = current.lower().strip().lstrip("!/")
    active_role = get_active_agent_role()
    role_jobs = get_role_sidecar_jobs(active_role)
    choices: list[app_commands.Choice[str]] = []
    seen: set[str] = set()

    for job_name, entry in role_jobs.items():
        desc = str(entry.get("description", ""))
        label = f"{job_name} — {desc}"[:100]
        if not cur or cur in job_name.lower() or cur in desc.lower():
            choices.append(app_commands.Choice(name=label, value=job_name))
            seen.add(job_name)

    if active_role == "zero":
        for k, desc in sorted(ON_DEMAND_TRIGGERS.items()):
            job_name = k.lstrip("/")
            if job_name in seen:
                continue
            short_desc = desc.split(".")[0].replace("Run the ", "").replace("Run ", "")
            label = f"{job_name} — {short_desc}"[:100]
            if not cur or cur in job_name.lower() or cur in short_desc.lower():
                choices.append(app_commands.Choice(name=label, value=job_name))
                seen.add(job_name)

    return choices[:25]


@bot.tree.command(name="logs", description="Run on-demand NAS log review across containers")
@app_commands.describe(since="Time range to scan logs for (default: 24h)")
async def slash_logs(interaction: discord.Interaction, since: str = "24h"):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        from tools.sidecars import run_sidecar_job, run_nas_log_review
        ok, rep, _ = await asyncio.to_thread(run_sidecar_job, "nas_logs", "NAS Log Review", run_nas_log_review, since=since)
        chunks = chunk_text(rep, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error running NAS log review: {e}")


@bot.tree.command(name="triage", description="Run on-demand nightly agenda & inbox triage briefing")
async def slash_triage(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        from tools.sidecars import run_sidecar_job, run_nightly_triage
        ok, rep, _ = await asyncio.to_thread(run_sidecar_job, "triage", "Nightly Triage & Briefing", run_nightly_triage)
        chunks = chunk_text(rep, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error running triage briefing: {e}")


@bot.tree.command(name="heartbeat", description="Run infrastructure heartbeat check")
async def slash_heartbeat(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        from tools.sidecars import run_sidecar_job, run_heartbeat_sweep
        ok, rep, _ = await asyncio.to_thread(run_sidecar_job, "heartbeat", "Heartbeat Sweep", run_heartbeat_sweep)
        chunks = chunk_text(rep, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error running heartbeat sweep: {e}")


@bot.tree.command(name="tasks", description="Show active projects and task tracker")
async def slash_tasks(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        res = await asyncio.to_thread(subprocess.run, ["python3", "/workspace/tools/task_manager.py", "summary"], capture_output=True, text=True, timeout=15)
        out = res.stdout.strip() or res.stderr.strip() or "No tasks found."
        chunks = chunk_text(out, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error querying tasks: {e}")


@bot.tree.command(name="sidecars", description="Show sidecar execution health and recent status")
async def slash_sidecars(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        from tools.sidecars import format_sidecar_status_summary
        rep = await asyncio.to_thread(format_sidecar_status_summary)
        chunks = chunk_text(rep, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error querying sidecars: {e}")


@bot.tree.command(name="title", description="Rename the current Discord thread")
@app_commands.describe(new_title="New title for the thread")
async def slash_title(interaction: discord.Interaction, new_title: str):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    ch = interaction.channel
    if not isinstance(ch, discord.Thread):
        await interaction.response.send_message("⚠️ `/title` can only be used inside a Discord Thread.", ephemeral=True)
        return
    clean_name = new_title.strip()
    if not clean_name.startswith("🧵"):
        clean_name = f"🧵 {clean_name}"
    try:
        await ch.edit(name=clean_name[:100])
        await interaction.response.send_message(f"✅ Renamed thread to: **{clean_name}**")
    except Exception as e:
        await interaction.response.send_message(f"⚠️ Failed to rename thread: {e}", ephemeral=True)


@bot.tree.command(name="queue", description="Display the unified FORGE build queue, active tasks, and pending Decision Cards")
async def slash_queue(interaction: discord.Interaction):
    ok, err = _check_slash_authorized(interaction)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    try:
        from tools.forge import format_queue_digest
        rep = await asyncio.to_thread(format_queue_digest, interaction.channel_id)
        chunks = chunk_text(rep, limit=1950)
        for i, c in enumerate(chunks):
            if i == 0:
                await interaction.followup.send(c)
            else:
                await interaction.channel.send(c)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Error querying FORGE queue: {e}")


@bot.listen("on_interaction")
async def on_button_interaction(interaction: discord.Interaction):
    if interaction.type == discord.InteractionType.component:
        cid = (interaction.data or {}).get("custom_id", "")
        if cid.startswith(("choice:", "forge_approve:", "forge_dismiss:", "forge_edit:", "brief_fyi:", "brief_next:")):
            user = getattr(interaction, "user", None)
            if getattr(user, "id", None) != OWNER_USER_ID:
                await _send_ephemeral_denial(
                    interaction,
                    "🔒 Unauthorized: interactive controls are restricted to the bot owner.",
                )
                return
        if cid.startswith("choice:"):
            choice_text = cid[7:]
            try:
                is_done = interaction.response.is_done()
                if asyncio.iscoroutine(is_done):
                    is_done = await is_done
                if not is_done:
                    await interaction.response.defer()
            except Exception:
                pass
            try:
                if interaction.message:
                    view = discord.ui.View.from_message(interaction.message)
                    for item in view.children:
                        item.disabled = True
                    await interaction.message.edit(view=view)
            except Exception:
                pass
            await _button_choice_callback(choice_text, interaction)
        elif cid.startswith(("forge_approve:", "forge_dismiss:", "forge_edit:")):
            action_prefix, decision_id = cid.split(":", 1)
            if action_prefix == "forge_edit":
                try:
                    import tools.forge
                    with tools.forge.get_db_connection(tools.forge.FORGE_DB_PATH) as conn:
                        row = conn.execute(
                            "SELECT title, summary, handler_type, payload_json, channel_id, status "
                            "FROM forge_decisions WHERE id = ?",
                            (decision_id,),
                        ).fetchone()
                    if not row:
                        await interaction.response.send_message(
                            "⚠️ Decision Card not found.",
                            ephemeral=True,
                        )
                        return
                    status = str(row["status"] or "").strip()
                    if status != "pending":
                        await interaction.response.send_message(
                            f"⚠️ This Decision Card is already {status}.",
                            ephemeral=True,
                        )
                        return

                    raw_payload = row["payload_json"]
                    cur_payload: dict = {}
                    if isinstance(raw_payload, dict):
                        cur_payload = dict(raw_payload)
                    elif raw_payload:
                        try:
                            parsed_payload = json.loads(raw_payload)
                            if isinstance(parsed_payload, dict):
                                cur_payload = parsed_payload
                        except Exception:
                            cur_payload = {}

                    raw_ch = row["channel_id"]
                    if raw_ch in (None, "", 0, "0"):
                        raw_ch = (
                            getattr(interaction, "channel_id", None)
                            or getattr(getattr(interaction, "channel", None), "id", None)
                        )
                    try:
                        target_ch = int(raw_ch) if raw_ch not in (None, "", 0, "0") else None
                    except (TypeError, ValueError):
                        target_ch = None

                    handler_type = str(row["handler_type"] or "").strip()
                    modal = tools.forge.build_decision_edit_modal(
                        decision_id,
                        handler_type,
                        cur_payload,
                        db_path=tools.forge.FORGE_DB_PATH,
                        on_wake_callback=_dispatch_decision_edit_wake,
                        channel_id=target_ch,
                        title=str(row["title"] or ""),
                        summary=str(row["summary"] or ""),
                    )
                    await interaction.response.send_modal(modal)
                except Exception as me:
                    try:
                        is_done = interaction.response.is_done()
                        if asyncio.iscoroutine(is_done):
                            is_done = await is_done
                        if not is_done:
                            await interaction.response.send_message(f"⚠️ Could not open edit modal: {me}", ephemeral=True)
                    except Exception:
                        pass
                return

            try:
                is_done = interaction.response.is_done()
                if asyncio.iscoroutine(is_done):
                    is_done = await is_done
                if not is_done:
                    await interaction.response.defer()
            except Exception:
                pass

            if interaction.message:
                try:
                    view = discord.ui.View.from_message(interaction.message)
                    for item in view.children:
                        item.disabled = True
                    if action_prefix == "forge_approve":
                        import tools.forge
                        with tools.forge.get_db_connection(tools.forge.FORGE_DB_PATH) as conn:
                            row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
                        if row:
                            can_execute = (
                                row["status"] == "pending"
                                or (row["handler_type"] == "bridge_reload" and row["status"] in ("pending", "expired"))
                            )
                            if can_execute:
                                row_dict = dict(row)
                                row_dict["status"] = "executing"
                                embed_dict = tools.forge.render_decision_card_embed(row_dict)
                                embed = discord.Embed.from_dict(embed_dict) if embed_dict else None
                                if getattr(interaction.message, "embeds", None):
                                    await interaction.message.edit(content="", embed=embed, view=view)
                                elif getattr(interaction.message, "content", None):
                                    card_text = tools.forge.format_decision_card_text(row_dict)
                                    await interaction.message.edit(content=card_text, view=view)
                                else:
                                    await interaction.message.edit(content="", embed=embed, view=view)
                            else:
                                await interaction.message.edit(view=view)
                        else:
                            await interaction.message.edit(view=view)
                    else:
                        await interaction.message.edit(view=view)
                except Exception as e:
                    print(f"[Bridge] Error setting in-progress state for Decision Card {decision_id}: {e}")

            import tools.forge
            try:
                if action_prefix == "forge_approve":
                    res = await asyncio.to_thread(
                        tools.forge.execute_decision,
                        decision_id,
                        interaction.user.id,
                        db_path=tools.forge.FORGE_DB_PATH,
                    )
                else:
                    res = await asyncio.to_thread(
                        tools.forge.dismiss_decision,
                        decision_id,
                        interaction.user.id,
                        db_path=tools.forge.FORGE_DB_PATH,
                    )
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}

            is_self_reload = (
                action_prefix == "forge_approve"
                and bool(res.get("ok"))
                and res.get("handler_type") == "bridge_reload"
                and str(res.get("target_agent") or "zero").strip().lower() == tools.forge._get_current_agent_key()
            )
            if is_self_reload:
                _clear_reload_flags()

            is_already_executing = (not res.get("ok")) and ("already executing" in str(res.get("error", "")))
            if not is_already_executing and interaction.message:
                try:
                    view = discord.ui.View.from_message(interaction.message)
                    for item in view.children:
                        item.disabled = True
                    fmt_embed = res.get("formatted_embed")
                    fmt_card = res.get("formatted_card")
                    if not fmt_embed and not fmt_card:
                        with tools.forge.get_db_connection(tools.forge.FORGE_DB_PATH) as conn:
                            db_row = conn.execute("SELECT * FROM forge_decisions WHERE id = ?", (decision_id,)).fetchone()
                        if db_row:
                            fmt_embed = tools.forge.render_decision_card_embed(db_row)
                            fmt_card = tools.forge.format_decision_card_text(db_row)
                    if fmt_embed:
                        embed = discord.Embed.from_dict(fmt_embed)
                        await interaction.message.edit(content="", embed=embed, view=view)
                    elif fmt_card:
                        await interaction.message.edit(content=fmt_card, view=view)
                except Exception:
                    pass

            if not res.get("ok") and not is_already_executing:
                try:
                    await interaction.followup.send(
                        f"⚠️ {res.get('error', 'Action could not be executed.')}",
                        ephemeral=True,
                    )
                except Exception:
                    pass

            if is_self_reload:
                try:
                    _clear_reload_flags()
                    initiator_name = str(
                        getattr(interaction.user, "display_name", None)
                        or getattr(interaction.user, "name", "user")
                        or "user"
                    )
                    await _execute_reload(
                        interaction.channel,
                        initiator=initiator_name,
                        reason=f"Approved Decision Card {decision_id}",
                        announce=True,
                    )
                except Exception as re_err:
                    print(f"[Bridge] Error executing reload from Decision Card {decision_id}: {re_err}")

            wake_prompt = str(res.get("wake_prompt") or "").strip()
            if (
                action_prefix == "forge_approve"
                and bool(res.get("ok"))
                and bool(wake_prompt)
                and not is_self_reload
                and not res.get("fenced")
            ):
                wake_key = f"dec-wake-{decision_id}"
                if wake_key not in _DISPATCHED_DECISION_WAKES:
                    target_ch_raw = (
                        res.get("channel_id")
                        or getattr(interaction, "channel_id", None)
                        or getattr(getattr(interaction, "channel", None), "id", None)
                    )
                    if target_ch_raw is not None:
                        if len(_DISPATCHED_DECISION_WAKES) >= _DECISION_WAKE_DEDUP_CAP:
                            _DISPATCHED_DECISION_WAKES.pop(next(iter(_DISPATCHED_DECISION_WAKES)), None)
                        _DISPATCHED_DECISION_WAKES[wake_key] = time.time()
                        try:
                            target_ch = int(target_ch_raw)
                            await _dispatch_scheduled(
                                prompt=wake_prompt,
                                job_name=f"Decision Card Wake ({decision_id})",
                                channel_id=target_ch,
                                job_id=wake_key,
                            )
                        except Exception as wake_err:
                            _DISPATCHED_DECISION_WAKES.pop(wake_key, None)
                            print(f"[Bridge] Error dispatching wake_prompt for Decision Card {decision_id}: {wake_err}")
        elif cid.startswith("brief_fyi:"):
            await handle_brief_fyi_button_interaction(interaction, bot)
        elif cid.startswith("brief_next:"):
            await handle_brief_next_step_button_interaction(interaction, bot)


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    try:
        from tools.bridge_voice import handle_voice_state_update
        await handle_voice_state_update(bot, member, before, after)
    except Exception as ve:
        print(f"[Bridge] Error in on_voice_state_update: {ve}")


@bot.tree.command(name="voice", description="Join, leave, or check Zero's Gemini Live voice session in #zero-voice")
@app_commands.describe(action="join, leave, or status (default: join)", model="Optional Live model override (default: gemini-4-live)")
async def slash_voice(interaction: discord.Interaction, action: str = "join", model: str = ""):
    ok, err = _check_slash_authorized(interaction, require_home=True)
    if not ok:
        await _send_ephemeral_denial(interaction, err)
        return
    await interaction.response.defer()
    from tools.bridge_voice import ZERO_VOICE_CHANNEL_ID, get_voice_manager
    mgr = get_voice_manager(bot)
    act = action.lower().strip()

    if act in ("status", "info"):
        st = mgr.get_status_dict()
        if st["active"]:
            await interaction.followup.send(
                f"🎙️ **Zero Live Voice is ACTIVE** in <#{st['channel_id']}>\n"
                f"- **Model:** `{st['model']}` | **Voice:** `{st['voice']}`\n"
                f"- **Uptime:** {st['uptime_seconds']}s | **Audio:** {st['input_audio_seconds']}s in / {st['output_audio_seconds']}s out (~{st['est_audio_tokens']:,} audio tokens)"
            )
        else:
            await interaction.followup.send(
                f"🔇 **Zero Live Voice is idle.** Hop into <#{ZERO_VOICE_CHANNEL_ID}> (auto-joins) or run `/voice join`."
            )
        return

    if act in ("leave", "stop", "disconnect", "off"):
        rep = await mgr.stop_session()
        await interaction.followup.send(rep)
        return

    target_vc = None
    if getattr(interaction.user, "voice", None) and getattr(interaction.user.voice, "channel", None):
        target_vc = interaction.user.voice.channel
    if not target_vc:
        target_vc = bot.get_channel(ZERO_VOICE_CHANNEL_ID)
    if not target_vc and interaction.guild:
        try:
            target_vc = await interaction.guild.fetch_channel(ZERO_VOICE_CHANNEL_ID)
        except Exception:
            pass
    if not target_vc:
        await interaction.followup.send("⚠️ Could not locate `#zero-voice` channel.")
        return

    ok, rep = await mgr.start_session(target_vc, notify_channel=interaction.channel, model_override=model.strip() or None)
    await interaction.followup.send(rep)


@bot.event
async def on_message(msg: discord.Message):
    try:
        from tools.bridge_seerr_watcher import notify_seerr_message
        notify_seerr_message(msg)
    except Exception as se:
        print(f"[Bridge] Warning notifying Seerr fast watcher: {se}")
    await handle_message(
        msg=msg,
        bot=bot,
        home_turn_queue=home_turn_queue,
        ext_turn_queue=ext_turn_queue,
        reload_fn=_execute_reload,
        active_model_getter=_get_active_model,
        active_model_setter=_set_active_model,
    )


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    await handle_raw_reaction_event(payload, bot=bot, added=True)


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    await handle_raw_reaction_event(payload, bot=bot, added=False)



if __name__ == "__main__":
    if not TOKEN:
        print("[Antigravity] ERROR: DISCORD_BOT_TOKEN is not set.")
        exit(1)
    bot.run(TOKEN)
