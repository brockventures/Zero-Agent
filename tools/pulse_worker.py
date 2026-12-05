#!/usr/bin/env python3
"""
pulse_worker.py - Autonomous Shard Worker Daemon for PULSE (Peer Uplink for LAN Shard Exchange).

Runs quietly on a Zero shard (e.g. Ryan's Windows desktop RTX 3060 Ti 'desktop-gpu'):
  1. Sends periodic heartbeats to Zero Prime's PULSE hub with live GPU/VRAM state.
  2. Polls for inbound tasks addressed to this shard.
  3. Detects intensive GPU use (gaming / 3D workloads) via nvidia-smi:
     - Waits briefly (default 30s) in case of a transient spike.
     - If still busy, reports a graceful deferral back to Zero Prime so Ryan gets
       notified the job is queued until the PC is idle.
     - Once the PC stays continuously idle (default 60s), automatically claims and
       executes deferred tasks and sends the final completion reply back to Prime.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
if str(WORKSPACE_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT / "tools"))

import pulse

# Routine Windows desktop, browser, chat, and local-AI executables that do NOT count as "gaming/intensive".
BENIGN_GPU_PROCESSES = {
    "explorer.exe",
    "dwm.exe",
    "searchhost.exe",
    "shellexperiencehost.exe",
    "shellhost.exe",
    "startmenuexperiencehost.exe",
    "textinputhost.exe",
    "applicationframehost.exe",
    "lockapp.exe",
    "systemsettings.exe",
    "crossdeviceresume.exe",
    "widgets.exe",
    "msedgewebview2.exe",
    "nvidia overlay.exe",
    "nvcontainer.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "discord.exe",
    "spotify.exe",
    "steam.exe",
    "steamwebhelper.exe",
    "epicwebhelper.exe",
    "antigravity.exe",
    "code.exe",
    "lm studio.exe",
    "llmster.exe",
    "llama-server.exe",
    "python.exe",
    "pythonw.exe",
    "terminal.exe",
    "windowsterminal.exe",
}

DEFAULT_CAPABILITIES = ["rtx3060ti", "lm-studio", "comfyui", "windows", "local-gpu"]
_PROC_LINE_RE = re.compile(r"^\|\s*\d+\s+\S+\s+\S+\s+\d+\s+[CG+]+\s+(.+?)\s+(?:\d+MiB|N/A)\s*\|$")


def parse_nvidia_smi_processes(smi_output: str) -> list[str]:
    """Extract lowercase process basenames from full `nvidia-smi` output."""
    names: list[str] = []
    for line in smi_output.splitlines():
        m = _PROC_LINE_RE.match(line.strip())
        if not m:
            continue
        raw_path = m.group(1).strip()
        base = raw_path.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base and base not in names:
            names.append(base)
    return names


def detect_gpu_busy(
    vram_busy_mb: int = 2600,
    util_busy_pct: int = 50,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Inspect NVIDIA GPU state to determine if the PC is busy with gaming or heavy 3D work.
    Returns (is_busy, reason, telemetry_dict).
    """
    if not shutil.which("nvidia-smi"):
        return False, "", {"gpu_available": False}

    try:
        q = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if q.returncode != 0 or not q.stdout.strip():
            return False, "", {"gpu_available": False}
        parts = [p.strip() for p in q.stdout.strip().splitlines()[0].split(",")]
        telemetry: dict[str, Any] = {
            "gpu_available": True,
            "gpu": parts[0],
            "vram_total_mb": int(parts[1]),
            "vram_used_mb": int(parts[2]),
            "vram_free_mb": int(parts[3]),
            "gpu_util_pct": int(parts[4]),
        }

        full = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=5, check=False)
        procs = parse_nvidia_smi_processes(full.stdout if full.returncode == 0 else "")
        intensive = [p for p in procs if p not in BENIGN_GPU_PROCESSES]
        telemetry["intensive_processes"] = intensive

        if intensive:
            return (
                True,
                f"active GPU app ({', '.join(intensive[:3])}, {telemetry['vram_used_mb']} MB VRAM, {telemetry['gpu_util_pct']}% util)",
                telemetry,
            )
        if telemetry["vram_used_mb"] >= vram_busy_mb and telemetry["gpu_util_pct"] >= util_busy_pct:
            return (
                True,
                f"high GPU load ({telemetry['vram_used_mb']} MB VRAM used, {telemetry['gpu_util_pct']}% util)",
                telemetry,
            )
        return False, "", telemetry
    except Exception as exc:
        return False, "", {"gpu_available": False, "error": str(exc)}


def _run_local_gpu_cli(args: list[str], timeout: int = 300) -> tuple[bool, str]:
    script = WORKSPACE_ROOT / "tools" / "local_gpu.py"
    proc = subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode == 0:
        return True, out or "OK"
    return False, err or out or f"local_gpu.py exited with {proc.returncode}"


def execute_shard_task(msg: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """Execute an inbound PULSE task locally on this shard."""
    mode = str(msg.get("mode") or "task").lower()
    kind = str(msg.get("kind") or "agent").lower()
    body = str(msg.get("body") or "").strip()
    payload = msg.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}

    if mode == "notify":
        return True, f"Notification received on shard: {body[:160]}", {}

    if kind == "status":
        ok, out = _run_local_gpu_cli(["status"], timeout=20)
        busy, reason, telem = detect_gpu_busy()
        return ok, out, {"busy": busy, "busy_reason": reason, "gpu": telem}

    if kind == "local_text":
        model = str(payload.get("model") or "general")
        ctx = str(payload.get("context_length") or (8192 if model == "smart" else 16384))
        cli_args = ["text", body, "--model", model, "--context-length", ctx]
        if payload.get("system"):
            cli_args.extend(["--system", str(payload["system"])])
        if payload.get("max_tokens"):
            cli_args.extend(["--max-tokens", str(payload["max_tokens"])])
        ok, out = _run_local_gpu_cli(cli_args, timeout=300)
        return ok, out, {"model": model}

    if kind == "local_image":
        prompt = str(payload.get("prompt") or body)
        cli_args = ["image", prompt]
        if payload.get("negative"):
            cli_args.extend(["--negative", str(payload["negative"])])
        if payload.get("width"):
            cli_args.extend(["--width", str(payload["width"])])
        if payload.get("height"):
            cli_args.extend(["--height", str(payload["height"])])
        if payload.get("out"):
            cli_args.extend(["--out", str(payload["out"])])
        else:
            out_dir = WORKSPACE_ROOT / "data" / "images"
            out_dir.mkdir(parents=True, exist_ok=True)
            cli_args.extend(["--out", str(out_dir / f"{msg['msg_id']}.png")])
        if payload.get("channel"):
            cli_args.extend(["--channel", str(payload["channel"])])
        if payload.get("caption"):
            cli_args.extend(["--caption", str(payload["caption"])])
        ok, out = _run_local_gpu_cli(cli_args, timeout=300)
        return ok, out, {}

    # Default 'agent' task: prefer headless agy CLI if installed, otherwise local LM Studio general model
    agy_bin = shutil.which("agy")
    if agy_bin:
        try:
            proc = subprocess.run(
                [agy_bin, "--print", body],
                cwd=str(WORKSPACE_ROOT),
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            if proc.returncode == 0 and out:
                return True, out, {"executor": "agy"}
            return False, err or out or f"agy exited with {proc.returncode}", {"executor": "agy"}
        except Exception as exc:
            return False, f"agy execution error: {exc}", {"executor": "agy"}

    ok, out = _run_local_gpu_cli(["text", body, "--model", "general"], timeout=300)
    return ok, out, {"executor": "local_gpu:general"}


def _requires_gpu_idle(msg: dict[str, Any]) -> bool:
    mode = str(msg.get("mode") or "task").lower()
    kind = str(msg.get("kind") or "agent").lower()
    if mode == "notify" or kind == "status":
        return False
    return True


def run_worker_loop(
    shard_id: str,
    capabilities: list[str],
    poll_sec: float = 5.0,
    heartbeat_sec: float = 30.0,
    busy_wait_sec: float = 30.0,
    idle_settle_sec: float = 60.0,
    once: bool = False,
) -> int:
    last_hb = 0.0
    idle_since: float | None = None
    print(f"[PULSE Worker] Starting shard='{shard_id}' (busy_wait={busy_wait_sec}s, idle_settle={idle_settle_sec}s)", flush=True)

    while True:
        now = time.time()
        busy, busy_reason, telem = detect_gpu_busy()

        if busy:
            idle_since = None
        elif idle_since is None:
            idle_since = now

        idle_duration = (now - idle_since) if idle_since is not None else 0.0
        shard_status = "busy_gaming" if busy else "online"

        if (now - last_hb) >= heartbeat_sec:
            hb_code, _ = pulse.pulse_request(
                "/v1/shards/heartbeat",
                method="POST",
                payload={
                    "shard_id": shard_id,
                    "hostname": socket.gethostname(),
                    "status": shard_status,
                    "capabilities": capabilities,
                    "meta": {"busy_reason": busy_reason, "gpu": telem},
                },
                shard_override=shard_id,
            )
            if 200 <= hb_code < 300:
                last_hb = now

        # Claim new queued messages (always), plus deferred messages once PC has been continuously idle
        include_deferred = (not busy) and (idle_duration >= idle_settle_sec)
        qs = f"shard={shard_id}&claim=1&include_deferred={'1' if include_deferred else '0'}&limit=3"
        code, data = pulse.pulse_request(f"/v1/messages/inbox?{qs}", shard_override=shard_id)

        if 200 <= code < 300 and isinstance(data, dict):
            for msg in data.get("messages") or []:
                msg_id = msg["msg_id"]
                if _requires_gpu_idle(msg):
                    # Re-check GPU busy right before executing; wait briefly for transient spikes
                    cur_busy, cur_reason, _ = detect_gpu_busy()
                    if cur_busy and busy_wait_sec > 0:
                        wait_deadline = time.time() + busy_wait_sec
                        while cur_busy and time.time() < wait_deadline:
                            time.sleep(min(10.0, max(1.0, wait_deadline - time.time())))
                            cur_busy, cur_reason, _ = detect_gpu_busy()

                    if cur_busy:
                        defer_msg = (
                            f"PC GPU is busy ({cur_reason}); job queued and will run automatically "
                            "once the PC is idle."
                        )
                        pulse.pulse_request(
                            f"/v1/messages/{msg_id}/defer",
                            method="POST",
                            payload={"reason": defer_msg},
                            shard_override=shard_id,
                        )
                        print(f"[PULSE Worker] Deferred {msg_id}: {defer_msg}", flush=True)
                        continue

                print(f"[PULSE Worker] Executing {msg_id} ({msg.get('mode')}/{msg.get('kind')})...", flush=True)
                ok, result_text, meta = execute_shard_task(msg)
                pulse.pulse_request(
                    f"/v1/messages/{msg_id}/reply",
                    method="POST",
                    payload={
                        "status": "done" if ok else "failed",
                        "result_text": result_text,
                        "result": meta,
                    },
                    shard_override=shard_id,
                )
                print(f"[PULSE Worker] Replied {msg_id} (ok={ok})", flush=True)

        if once:
            return 0
        time.sleep(poll_sec)


def main() -> int:
    parser = argparse.ArgumentParser(description="PULSE Autonomous Shard Worker")
    parser.add_argument("--shard", default=os.environ.get("PULSE_SHARD_ID", "desktop-gpu"))
    parser.add_argument("--capabilities", default=",".join(DEFAULT_CAPABILITIES))
    parser.add_argument("--poll-sec", type=float, default=5.0)
    parser.add_argument("--heartbeat-sec", type=float, default=30.0)
    parser.add_argument("--busy-wait-sec", type=float, default=30.0)
    parser.add_argument("--idle-settle-sec", type=float, default=60.0)
    parser.add_argument("--once", action="store_true", help="Run a single poll/heartbeat cycle and exit")
    args = parser.parse_args()

    caps = [c.strip() for c in args.capabilities.split(",") if c.strip()]
    return run_worker_loop(
        shard_id=args.shard,
        capabilities=caps,
        poll_sec=args.poll_sec,
        heartbeat_sec=args.heartbeat_sec,
        busy_wait_sec=args.busy_wait_sec,
        idle_settle_sec=args.idle_settle_sec,
        once=args.once,
    )


if __name__ == "__main__":
    raise SystemExit(main())
