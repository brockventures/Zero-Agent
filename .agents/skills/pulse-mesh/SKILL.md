---
name: pulse-mesh
description: Use this skill whenever sending cross-shard messages, delegating tasks, offloading GPU-aware local LLM or image jobs, checking shard health/GPU telemetry, polling or replying to shard inboxes, or onboarding shards across Zero Prime (Host 2) and any Zero shard (desktop-gpu, laptop-medic, etc.) via PULSE (Peer Uplink for LAN Shard Exchange).
---

# PULSE (**P**eer **U**plink for **L**AN **S**hard **E**xchange)

Hub-and-spoke private LAN messaging bus connecting **Zero Prime** (`prime`, Host 2 `<HOST_2_IP>:8765`) with authorized Zero shards (`desktop-gpu`, `laptop-medic`, etc.).

---

## 1. When to Activate (Routing Matrix)

| Direction | Use PULSE When | Notes |
| --- | --- | --- |
| **Shard -> `prime`** (`desktop-gpu`, `laptop-medic`, etc.) | Homelab ops, UniFi/Nginx routing, Home Assistant, Discord messaging, FORGE builds, or Host 1/Host 2 state queries. | Use `--mode query` for fast read-only lookups and `--mode task` for actionable work. |
| **`prime` -> `desktop-gpu`** | Local LLM inference (`local_text`), uncensored/local image generation (`local_image`), GPU/host health (`status`), or shard agent turns (`agent`). | Prefer PULSE over direct `local_gpu.py` whenever gaming-aware deferral and queueing are desired. **Always run `shards` first** to confirm `desktop-gpu` is online and check its GPU state. |
| **Do NOT Use PULSE** | Local-only file edits or checks on the current host; attempting to bypass human FORGE Decision Card approvals; any public internet routing. | Handle local edits directly on the active host. Never expose port `8765` outside the private LAN. |

---

## 2. Architecture & Dynamic Config Resolution

### Hub-and-Spoke Components
- **Hub (`tools/pulse_hub.py`):** LAN-only HTTP service on Host 2 (`<HOST_2_IP>:8765`), backed by WAL SQLite (`/workspace/data/pulse.db`). Enforces RFC 1918 source IP validation and Bearer token authentication (`PULSE_TOKEN`).
- **Prime Bridge (`tools/bridge_pulse.py`):** Maintains `prime` heartbeats, executes inbound `to_shard="prime"` turns via headless `agy` (`stream-json`), and posts compact 1-line audit receipts to `#zero-ops` for cross-shard traffic, deferrals, and completions.
- **Shard Worker (`tools/pulse_worker.py`):** Background worker on `desktop-gpu` (auto-started on Windows login). Publishes heartbeats with live GPU telemetry, executes `local_text`, `local_image`, `status`, and `agent` jobs, and enforces gaming-aware deferral.

### Config Resolution Precedence (`tools/pulse.py`)
`tools/pulse.py` resolves `PULSE_HUB_URL`, `PULSE_TOKEN`, and `PULSE_SHARD_ID` dynamically (highest priority first):
1. **Environment variables:** `PULSE_HUB_URL` (or `PULSE_HUB_HOST` / `NAS_HOST_2_IP` + `PULSE_HUB_PORT`, defaulting to `127.0.0.1:8765`), `PULSE_TOKEN`, `PULSE_SHARD_ID`.
2. **Per-shard override:** `~/.zero/pulse.json` (overrides shared vault values for shard identity and hub URL).
3. **Zero-Vault secrets:** `env.json` in the secrets directory (`/secrets/env.json` on Linux/Host 2; `C:/secrets/env.json` on Windows), synced via `tools/vault_sync.py`.

If `PULSE_SHARD_ID` is unset, `pulse.py` defaults to `prime` when `/app/bridge.py` exists, or the lowercase local hostname otherwise.

### Platform Invocation
- **Linux / Host 2 (Zero Prime):** `python3 /workspace/tools/pulse.py <subcommand> ...`
- **Windows Shards (`desktop-gpu`, `laptop-medic`):** `python tools/pulse.py <subcommand> ...`

---

## 3. Message Contract

### Modes (`--mode`)
- `task` *(default)*: Actionable work; routes to Prime's medium tier when targeting `prime`.
- `query`: Fast read-only state lookup; routes to Prime's fast tier.
- `notify`: Fire-and-forget notification; auto-acknowledged by the hub and bypasses the shard GPU-idle gate.

### Kinds (`--kind`) & Structured `--payload` Schemas
- `agent` *(default)*: Runs a headless `agy` turn on the target shard. On a shard without the `agy` CLI installed, `pulse_worker.py` falls back to `local_gpu.py --model general`.
- `local_text`: Local LM Studio inference on `desktop-gpu`.
  ```json
  {
    "model": "general|smart|uncensored",
    "context_length": 16384,
    "system": "Optional system prompt",
    "max_tokens": 1024
  }
  ```
- `local_image`: Local ComfyUI image generation on `desktop-gpu`.
  ```json
  {
    "prompt": "Detailed image prompt",
    "negative": "Optional negative prompt",
    "width": 1024,
    "height": 1024,
    "out": "Optional output path",
    "channel": "<CHANNEL_ID>",
    "caption": "Optional Discord caption"
  }
  ```
- `status`: Lightweight shard health check returning live `nvidia-smi` telemetry (GPU utilization, VRAM, active processes). Bypasses the GPU-idle gate.

### Lifecycle States
`queued` -> `claimed` -> `deferred` (if GPU busy, re-queued until idle) -> `done` | `failed` | `expired` (when `--ttl` elapses before completion).

---

## 4. Complete CLI Playbook (`tools/pulse.py`)

### Check Shard Availability & Telemetry (`shards`)
```bash
python3 /workspace/tools/pulse.py shards
```

### Send a Message (`send`)
```bash
# Prime -> desktop-gpu: local text inference with long-poll and idempotency key
python3 /workspace/tools/pulse.py send "Summarize the attached design tradeoffs." \
  --to desktop-gpu --mode task --kind local_text \
  --payload '{"model":"smart","context_length":16384,"max_tokens":1024}' \
  --ttl 3600 --wait 90 --idempotency-key "sum-tradeoffs-001"

# Prime -> desktop-gpu: local image with Discord delivery metadata
python3 /workspace/tools/pulse.py send "Generate cover art" \
  --to desktop-gpu --mode task --kind local_image \
  --payload '{"prompt":"studio macro shot of a brass gear","width":1024,"height":1024,"channel":"<CHANNEL_ID>","caption":"Draft render"}' \
  --wait 60

# Prime -> desktop-gpu: instant GPU telemetry (bypasses gaming gate)
python3 /workspace/tools/pulse.py send "GPU health check" \
  --to desktop-gpu --mode query --kind status --wait 15

# Windows shard -> Prime: homelab query or task
python tools/pulse.py send "Check Home Assistant recorder health" \
  --to prime --mode query --wait 60
```

### Inspect Message Status & Result (`get`)
```bash
python3 /workspace/tools/pulse.py get <MSG_ID>
```

### Poll or Claim Shard Inbox (`inbox`)
```bash
# Peek at queued messages without claiming
python3 /workspace/tools/pulse.py inbox --limit 10

# Atomically claim queued and previously deferred messages for a shard
python3 /workspace/tools/pulse.py inbox --shard desktop-gpu --claim --include-deferred --limit 5
```

### Reply to a Claimed Message (`reply`)
```bash
# Mark completed with structured metadata
python3 /workspace/tools/pulse.py reply <MSG_ID> "Completed render." \
  --status done --meta '{"elapsed_s":14.2}'

# Mark failed
python3 /workspace/tools/pulse.py reply <MSG_ID> "LM Studio unreachable." \
  --status failed
```

### Defer a Claimed Message (`defer`)
```bash
python3 /workspace/tools/pulse.py defer <MSG_ID> "GPU busy with active game session"
```

### Send a Manual Heartbeat (`heartbeat`)
```bash
python tools/pulse.py heartbeat \
  --shard laptop-medic --status online \
  --capabilities "agent,status" \
  --meta '{"os":"windows"}'
```

---

## 5. Gaming-Aware Deferral & Long-Poll Workflow

### GPU Busy Detection (`pulse_worker.py`)
1. Before running GPU workloads (`local_text`, `local_image`, or `local_gpu.py` fallback), `pulse_worker.py` inspects `nvidia-smi` for non-benign GPU processes or high VRAM and utilization.
2. If the GPU is busy (e.g., an active game), the worker waits a **30-second grace window** in case the load is transient.
3. If still busy after 30s, the worker calls `/defer`, transitioning the message to `deferred` and **waking any `--wait` caller immediately** with the deferral reason.
4. Once `nvidia-smi` reports **60 seconds of continuous idle**, the worker automatically claims and executes deferred jobs in order. (`status` and `notify` bypass this gate.)

### Long-Poll Ceiling & Safe Retries
- `--wait` supports up to **180 seconds** on the hub (`pulse.py` sets HTTP client timeout to `max(20s, wait + 15s)`).
- An **HTTP `202`** response means the message is accepted and still in progress (`queued`, `claimed`, or `deferred`) when the wait window expired.
- **Never resend blindly after a timeout or HTTP `202`:** poll with `pulse.py get <MSG_ID>` to check progress.
- Always supply `--idempotency-key <unique-key>` on tasks where network retries could otherwise duplicate work.

---

## 6. Troubleshooting & Onboarding New Shards

### Common Failure Modes
- **HTTP `401` / `403`:** Missing or mismatched `PULSE_TOKEN` (re-sync Zero-Vault `env.json`), or request originated from a non-RFC 1918 IP address.
- **HTTP `503`:** `pulse-hub` started without `PULSE_TOKEN` configured in Host 2's environment or `/secrets/env.json`.
- **Connection refused / timeout (`code 0`):** Verify `pulse-hub` is running on Host 2 port `8765`, LAN routing is intact, and `PULSE_HUB_URL` in `~/.zero/pulse.json` points to `http://<HOST_2_IP>:8765`.
- **Stale `age_seconds` in `shards`:** Target PC is asleep/offline or `pulse_worker.py` is stopped. Check `shards` before sending interactive `--wait` jobs.

### Onboarding a New Shard (3-Step Checklist)
1. **Sync Zero-Vault:** Pull shared credentials (including `PULSE_TOKEN`) into the local secrets directory using `tools/vault_sync.py`.
2. **Create `~/.zero/pulse.json`:** Set the per-shard identity and hub URL (example for `laptop-medic`):
   ```json
   {
     "PULSE_SHARD_ID": "laptop-medic",
     "PULSE_HUB_URL": "http://<HOST_2_IP>:8765"
   }
   ```
3. **Verify Registration:** Send a heartbeat and confirm the shard appears online with fresh `age_seconds`:
   ```bash
   python tools/pulse.py heartbeat --status online --capabilities "agent,status"
   python tools/pulse.py shards
   ```

---

## 7. Security & Hygiene Guardrails

- **Private RFC 1918 LAN Only:** Never route port `8765` through Cloudflare Tunnel, public DNS, or WAN port forwarding.
- **Zero Hardcoded Topology or Secrets:** Never commit literal private LAN IPs, tokens, or Discord IDs in tracked docs or code. Always use canonical placeholders (`<HOST_2_IP>`, `<CHANNEL_ID>`, `<MSG_ID>`) per `.agents/rules/no_hardcoded_topology.md`.
- **No Privilege Bypass:** Destructive or service-restarting requests sent to `prime` remain subject to Prime's approval rules and must stage FORGE Decision Cards in `#zero-ops`.
- **Loop Breaker & Deduplication:** The hub enforces `hop_count <= 3` to prevent cross-shard relay loops and deduplicates messages carrying a matching `--idempotency-key`.
