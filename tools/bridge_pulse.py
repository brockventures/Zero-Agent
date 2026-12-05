#!/usr/bin/env python3
"""
bridge_pulse.py - Zero Prime bridge integration for PULSE (Peer Uplink for LAN Shard Exchange).

Runs as a lightweight asyncio loop inside Zero Prime's bridge.py:
  1. Keeps Zero Prime's own shard heartbeat fresh in data/pulse.db.
  2. Posts compact 1-line audit receipts to #zero-ops for all cross-shard traffic,
     deferrals (e.g. desktop GPU gaming), and completions.
  3. Claims inbound tasks addressed to 'prime', runs them via execute_agy_turn() in
     #zero-ops, and writes the reply back into pulse.db to wake waiting shards.
"""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path
from typing import Any

from tools import pulse_db

ZERO_OPS_CHANNEL_ID = 1544953279664889888
PULSE_POLL_INTERVAL_SECONDS = 2.5
PRIME_HEARTBEAT_INTERVAL_SECONDS = 30.0
PRIME_CAPABILITIES = ["prime", "nas-ops", "unifi", "discord", "ha", "forge"]


def _clip(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."


def format_audit_line(msg: dict[str, Any], phase: str = "initial") -> str:
    """Format a compact 1-line #zero-ops audit receipt for PULSE traffic."""
    src = msg.get("from_shard", "?")
    dst = msg.get("to_shard", "?")
    mid = msg.get("msg_id", "")
    mode = msg.get("mode", "task")
    kind = msg.get("kind", "agent")
    status = msg.get("status", "queued")

    if phase == "initial":
        snippet = _clip(msg.get("body", ""), 110)
        return f"📡 **PULSE** `{src}` -> `{dst}` ({mode}/{kind}, `{mid}`): {snippet}"
    if status == "deferred":
        reason = _clip(msg.get("defer_reason") or "busy", 120)
        return f"⏳ **PULSE** `{dst}` deferred `{mid}` (from `{src}`): {reason}"
    if status == "done":
        summary = _clip(msg.get("result_text") or "completed", 120)
        return f"✅ **PULSE** `{dst}` completed `{mid}` (for `{src}`): {summary}"
    if status == "failed":
        err = _clip(msg.get("result_text") or "failed", 120)
        return f"⚠️ **PULSE** `{dst}` failed `{mid}` (for `{src}`): {err}"
    return f"📡 **PULSE** `{mid}` status=`{status}`"


async def _post_zero_ops_line(bot: Any, text: str) -> None:
    try:
        ch = bot.get_channel(ZERO_OPS_CHANNEL_ID)
        if ch is None:
            ch = await bot.fetch_channel(ZERO_OPS_CHANNEL_ID)
        if ch is not None:
            await ch.send(text[:1950])
    except Exception as exc:
        print(f"[Bridge PULSE] Failed to post #zero-ops audit line: {exc}")


async def _flush_audit_receipts(bot: Any, db_path: Path | str = pulse_db.DEFAULT_DB_PATH) -> None:
    events = pulse_db.fetch_unaudited_events(limit=20, db_path=db_path)
    for msg in events:
        if not msg["audited"]:
            await _post_zero_ops_line(bot, format_audit_line(msg, phase="initial"))
            pulse_db.mark_audited(msg["msg_id"], initial=True, db_path=db_path)
        if msg["status"] in ("deferred", "done", "failed") and not msg["reply_audited"]:
            await _post_zero_ops_line(bot, format_audit_line(msg, phase="reply"))
            pulse_db.mark_audited(msg["msg_id"], reply=True, db_path=db_path)


def _extract_stream_json_text(raw_output: str) -> str:
    """Extract final assistant text from `agy --output-format=stream-json` output."""
    try:
        from tools.bridge_formatting import AgyStreamParser

        parser = AgyStreamParser()
        for line in raw_output.splitlines():
            parser.feed_line(line)
        text = (parser.get_final_response() or "").strip()
        if text:
            return text
    except Exception:
        pass

    import json as _json

    last_text = ""
    for line in raw_output.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = _json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict):
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                res_obj = obj["result"]
                if res_obj.get("response"):
                    return str(res_obj["response"]).strip()
                if res_obj.get("error"):
                    return str(res_obj["error"]).strip()
            if obj.get("type") == "result" and obj.get("result"):
                return str(obj["result"]).strip()
            msg = obj.get("message")
            if isinstance(msg, dict):
                parts = msg.get("content") or []
                if isinstance(parts, list):
                    joined = "".join(
                        str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
                    ).strip()
                    if joined:
                        last_text = joined
                elif isinstance(parts, str) and parts.strip():
                    last_text = parts.strip()
    return last_text or raw_output.strip()


async def _handle_prime_message(
    bot: Any,
    msg: dict[str, Any],
    db_path: Path | str = pulse_db.DEFAULT_DB_PATH,
) -> None:
    msg_id = msg["msg_id"]
    mode = msg.get("mode", "task")
    src = msg.get("from_shard", "shard")

    if mode == "notify":
        pulse_db.reply_message(msg_id, "Acknowledged by Zero Prime.", status="done", db_path=db_path)
        return

    prompt = (
        f"[PULSE INBOUND HANDOFF from shard '{src}' | msg_id={msg_id} | mode={mode} | kind={msg.get('kind', 'agent')}]\n"
        f"Request: {msg.get('body', '')}\n"
        f"Payload: {msg.get('payload', {})}\n\n"
        "Respond concisely with the factual result. Respect all homelab safety guardrails "
        "(never restart services autonomously; stage a FORGE Decision Card in #zero-ops if human approval is required)."
    )

    try:
        base_cmd = [
            "agy",
            "--add-dir=/workspace",
            f"-p={prompt}",
            "--output-format=stream-json",
            "--dangerously-skip-permissions",
            "--print-timeout=5m",
        ]
        selected_model = ""
        try:
            from tools.bridge_models import get_tier_model, is_model_error, preflight_model
            from tools.bridge_state import sync_credentials

            sync_credentials()
            tier = "fast" if mode == "query" else "medium"
            cand = get_tier_model(tier)
            selected_model, _ = preflight_model(cand)
        except Exception:
            is_model_error = lambda _txt: False  # noqa: E731

        async def _run_once(model_id: str) -> tuple[int, str, str]:
            cmd = list(base_cmd)
            if model_id:
                cmd.append(f"--model={model_id}")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd="/workspace",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=240.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return -1, "", "Prime execution timed out after 240s."
            return (
                int(proc.returncode or 0),
                (stdout_b or b"").decode("utf-8", errors="replace"),
                (stderr_b or b"").decode("utf-8", errors="replace"),
            )

        rc, stdout_s, stderr_s = await _run_once(selected_model)
        if rc != 0 and selected_model and (is_model_error(stdout_s) or is_model_error(stderr_s)):
            rc, stdout_s, stderr_s = await _run_once("")

        if rc == -1:
            pulse_db.reply_message(msg_id, stderr_s, status="failed", db_path=db_path)
            return

        reply_text = _extract_stream_json_text(stdout_s)
        if rc == 0 and reply_text:
            pulse_db.reply_message(msg_id, reply_text, status="done", db_path=db_path)
        else:
            err = reply_text or stderr_s.strip() or f"agy exited with {rc}"
            pulse_db.reply_message(msg_id, f"Prime execution error: {err[:400]}", status="failed", db_path=db_path)
    except Exception as exc:
        pulse_db.reply_message(msg_id, f"Prime execution error: {exc}", status="failed", db_path=db_path)


async def pulse_bridge_loop(
    bot: Any,
    db_path: Path | str = pulse_db.DEFAULT_DB_PATH,
) -> None:
    """Background loop for Zero Prime to audit PULSE traffic and execute inbound shard tasks."""
    try:
        from tools.bridge_state import is_vulcan_agent
        if is_vulcan_agent():
            return
    except Exception:
        pass

    pulse_db.init_db(db_path)
    last_hb = 0.0
    print(f"[Bridge PULSE] Worker initialized (db={db_path}).")

    while True:
        try:
            now = time.time()
            if (now - last_hb) >= PRIME_HEARTBEAT_INTERVAL_SECONDS:
                pulse_db.upsert_shard_heartbeat(
                    shard_id="prime",
                    hostname=socket.gethostname(),
                    lan_ip="127.0.0.1",
                    capabilities=PRIME_CAPABILITIES,
                    status="online",
                    db_path=db_path,
                )
                last_hb = now

            await _flush_audit_receipts(bot, db_path=db_path)

            inbox = pulse_db.fetch_inbox(
                to_shard="prime",
                claim=True,
                claimed_by="prime",
                limit=3,
                db_path=db_path,
            )
            for msg in inbox:
                await _handle_prime_message(bot, msg, db_path=db_path)
                await _flush_audit_receipts(bot, db_path=db_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[Bridge PULSE] Loop error: {exc}")

        await asyncio.sleep(PULSE_POLL_INTERVAL_SECONDS)
