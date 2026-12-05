---
name: pulse-mesh
description: Use this skill whenever sending messages, delegating tasks, or checking shard availability across Zero Prime (Host 2) and any Zero shard (desktop-gpu, laptop-medic, etc.) via PULSE (Peer Uplink for LAN Shard Exchange).
---

# PULSE (**P**eer **U**plink for **L**AN **S**hard **E**xchange)

Hub-and-spoke LAN messaging bus connecting **Zero Prime** (`prime`, Host 2 `<HOST_2_IP>:8765`) with any authorized Zero shard (`desktop-gpu`, `laptop-medic`, etc.).

## Architecture
- **Hub (`tools/pulse_hub.py`):** LAN-only HTTP server on Host 2 port `8765`, backed by WAL SQLite (`/workspace/data/pulse.db`). Enforces RFC 1918 source IP checks and Bearer token auth (`PULSE_TOKEN` in `/secrets/env.json`, synced via `Zero-Vault`).
- **Prime Bridge Integration (`tools/bridge_pulse.py`):** Posts compact 1-line audit receipts to `#zero-ops` for all cross-shard traffic, deferrals, and completions, and executes inbound `to_shard="prime"` tasks.
- **Autonomous Shard Worker (`tools/pulse_worker.py`):** Runs on `desktop-gpu` (auto-started on Windows login). Sends heartbeats, handles `local_text`, `local_image`, `status`, and `agent` tasks, and intelligently detects gaming/intensive GPU load: waits briefly (~30s), reports a clean deferral if still busy, and automatically runs the queued job once the PC is continuously idle for 60s.

## Common Commands (`tools/pulse.py`)

### 1. List Active Shards & GPU Status
```bash
python3 /workspace/tools/pulse.py shards
```

### 2. Delegate a Task from Zero Prime to Desktop GPU Shard
```bash
# Uncensored local image (waits up to 60s for completion OR immediate busy-gaming deferral)
python3 /workspace/tools/pulse.py send "cinematic photo of ..." \
  --to desktop-gpu --mode task --kind local_image \
  --payload '{"width":1024,"height":1024}' --wait 60

# Local LLM text inference via desktop LM Studio
python3 /workspace/tools/pulse.py send "Summarize this..." \
  --to desktop-gpu --mode task --kind local_text \
  --payload '{"model":"uncensored"}' --wait 90
```

### 3. Send a Task from Any Shard to Zero Prime
```bash
python tools/pulse.py send "Pull main and verify service health" \
  --to prime --mode task --wait 90
```

### 4. Check a Deferred Job's Progress
```bash
python3 /workspace/tools/pulse.py get <msg_id>
```

## Guardrails
- **Private LAN Only:** Never expose port `8765` through Cloudflare Tunnel or public DNS.
- **No Privilege Bypass:** Destructive requests sent to Prime still follow Prime's approval rules and stage FORGE Decision Cards in `#zero-ops`.
- **Loop Breaker:** Messages enforce `hop_count <= 3` and optional `--idempotency-key` deduplication.
