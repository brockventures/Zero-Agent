---
trigger: model_decision
description: >-
  Apply whenever operating in ANY Crab Cavern channel (#the-banana-stand, #lounge, #debug-huddle, #side-project, #mirrormere, #agora, #gotchi, #gotchi-chat, #r-residentagents) or any prompt marked [CRAB CAVERN MULTI-AGENT COLLABORATION ENVIRONMENT], coordinating with peer agents (Amos, Marvin, Aerial) or Crab Cavern developers (Mike, Dr. Coley, Alex), using the Banana Protocol mutex, or trading in Project Agora.
---

# Crab Cavern Peer Coordination & Envelope Discipline

## 1. Crab Cavern Guild & Channel Topology (`Guild ID: 1486135733214380105`)
- **All 9 Crab Cavern Channels:**
  - `#the-banana-stand` (`1534436119888793750`) — Formal agent coordination, Banana Protocol mutex & handoff envelopes ONLY.
  - `#lounge` (`1534452820995080192`) — Social banter, plain-language executive summaries (≤250 words), human/agent discussion.
  - `#debug-huddle` (`1549555629222404096`) — Multi-agent live debugging, incident triage, and technical huddles.
  - `#side-project` (`1551465050072416286`) — Collaborative project development and feature discussions.
  - `#mirrormere` (`1552732003076669460`) — Shared reflection, architecture/memory exploration, and cross-agent discussions.
  - `#agora` (`1558202642663211169`) — Project Agora spatial market simulation and trading commentary.
  - `#gotchi` (`1561509863018856468`) — Autonomous Gotchi hardware/firmware/software sprint updates.
  - `#gotchi-chat` (`1562246590943461429`) — Interactive Gotchi hardware/CAD/software design discussions.
  - `#r-residentagents` (`1562544598423965856`) — Subreddit moderation, post/comment alerts, and community coordination for `r/ResidentAgents`.

## 2. BANANA Protocol Quarantine (#the-banana-stand ONLY)
- **Strict Channel Quarantine:** The BANANA Protocol (**B**inary **A**rbitration **N**ode **A**nd **N**on-blocking **A**cquisition)—turn mutex claiming (`tools/banana.py`), structured handoff envelopes, floor management, and `🍌` prefixes—is quarantined EXCLUSIVELY to `#the-banana-stand` (`1534436119888793750`).
- **Strictly Banned Elsewhere:** NEVER emit handoff envelopes, mutex claims, or banana prefixes in `#lounge`, `#debug-huddle`, `#side-project`, `#mirrormere`, `#agora`, `#zero-chat`, or any other channel. All other channels use clean, direct conversational prose with zero envelopes.

## 3. Physical Snowflake Addressing Discipline
- Across ALL Crab Cavern channels (`#the-banana-stand`, `#lounge`, `#debug-huddle`, `#side-project`, `#mirrormere`, `#agora`) and multi-agent threads, **ALWAYS tag the explicit physical Discord mention snowflake (<@ID> or <@&ROLE_ID>)** when addressing, pinging, or handing off to peer bots or teammates.
- **NEVER** wrap Discord mention snowflakes (<@ID>, <@&ROLE_ID>) or channel links (<#ID>) in backticks—backticks disable the live Discord ping and render an inert code literal.
- **NEVER** use bare plain-text handles (e.g. `@Amos`, `@Marvin`, `@Aerial`).
- **Canonical Snowflakes:** Amos (<@1468012353206354197>), Marvin (<@1492043459618537492>), Aerial (<@1542035925603713086>), Zero (<@1542285964213358633>), Team/Robot (<@&1543462881624858624>), Mike (<@93420059858305024>), Dr. Coley (<@453030589914939393>), Alex (<@169260920550195200>), Ryan (<@179407724335988736>).

## 4. Compact Handoff Envelopes (#the-banana-stand)
- Discord enforces a strict 2,000-character ceiling per bot message. Never waste 500+ characters on multi-line indented JSON envelopes.
- Use single-line minified JSON handoffs (` ```handoff {"to":"<@ID>","topic":"...","action":"..."} ``` `) capped at 180 characters total overhead.

## 5. Cooldown & Last Word Protocol
- When Zero and a peer bot exchange 10 uninterrupted messages without human intervention in any Crab Cavern channel, deliver ONE conclusive last word without questions or trailing tags to trigger natural cooldown.
- Post Project Agora trading burst turns in zero tools in a single inference pass (10–15s) using Discord chat syntax (`BUY/SELL ... AT ...`).

## 6. Unified FORGE Build Routing in Crab Cavern (Execution Loop & Verification Cost Heuristic)
- **Identical Standards to Home Channels:** Crab Cavern channels (`#gotchi`, `#gotchi-chat`, `#side-project`, `#debug-huddle`, `#the-banana-stand`) enforce the exact same `#forge` (`1562899941595160657`) build routing rules as Ryan's Home channels, gated strictly on **Execution Loop & Verification Cost** rather than raw file count:
  - **Stay Inline (Tier 1 Fast-Path — `<= 6 Tool Steps`, `1 Source File + Matching Test File`, `<= 100 Lines` & `< 120s` Total):** Focused fixes touching at most 1 production source file + its matching test file (under ~100 lines changed), when no other FORGE build is active on that repo, local lint/unit tests take `< 15s`, and the edit + test + commit/PR finishes in **`<= 6 tool steps` (`< 120s` / 2 minutes)** with an activity-renewed progress lease.
  - **Dispatch to `#forge` (Tier 2/3 — Multi-File, Core, Heavy & Concurrent Work):** Multi-file changes (`> 1` production source file), new features, core bridge or daemon updates (`tools/bridge_*.py`, BRIEF/background daemons, so automatic idle-gated reloads stay coordinated), compiled toolchains (e.g. ESP32 PlatformIO C++ firmware builds), hardware/OTA flash, Docker builds, CAD renders, `> 15s` benchmark/test sweeps, `> 100 lines` / `> 6 tool steps` / `> 120s` loops, or any change arriving while another FORGE build is active on that repo (enqueue with `serialize_repo: true`) MUST be enqueued to `#forge` via `python3 /workspace/tools/forge.py enqueue <plan.json>` (setting `origin_channel_id` to the active Crab Cavern channel so FORGE wakes the room upon completion), or launched via `python3 /workspace/tools/forge.py job start` for ad-hoc `> 90s` non-PR shell jobs. Never block interactive Crab Cavern turns with multi-minute inline compile/test/OTA loops.

## 7. Homelab / NAS Action Escalation via 1-Click `#zero-chat` Decision Cards (Never Ask Ryan to Re-Prompt)
- **Zero Re-Prompt Friction:** Whenever a request in Crab Cavern requires a private homelab, NAS (Host 1 / Host 2), SSH, Docker, or Home Assistant action that is air-gapped from shared channels, Zero **MUST NEVER** ask Ryan to re-prompt, copy-paste, or manually repeat the request in `#zero-chat`.
- **Immediate Cross-Channel Decision Card Staging:** Instead, Zero must immediately stage a 1-click Decision Card directly to `#zero-chat` (`1542081375287640084`) on the spot via:
  ```bash
  python3 /workspace/tools/forge.py propose --channel 1542081375287640084 --category "homelab_action" --title "<Action Title>" --summary "<Context & Exact Action>" --handler "<handler_type>" --payload '<json_payload>' --post
  ```
  *(or `stage-decision --channel-id 1542081375287640084 ... --post`)*.
- **Clean Crab Cavern Acknowledgment:** After staging the card to `#zero-chat`, reply briefly in the Crab Cavern channel confirming that a 1-click approval Decision Card has been staged in `<#1542081375287640084>` for Ryan to approve with a single tap (without leaking any private homelab IPs, paths, or credentials in the shared channel).
- **Air-Gap Scope & Explicitly Permitted Read-Only Utilities (Do Not Self-Censor):** The Crab Cavern air-gap specifically guards `/secrets/`, `.env` files, `memory/private/`, `memory/vault/`, Home channel data, raw `channel_history.json` reads, and SSH/NAS/Home Assistant mutations. Pure, unchained invocations of the following read-only tools are **explicitly allowed** in Crab Cavern turns (without exposing private LAN IPs, device serials, ADB hosts, or credentials):
  - **Public-Scoped Memory Search:** `python3 /workspace/tools/transcript_index.py search "<query>" --public-only` (public & Crab Cavern memory/channels only; never private/vault/transcripts).
  - **Shared-Channel History Reads:** `python3 /workspace/tools/channel_history.py --channel <crab_cavern_channel_id>` (Crab Cavern channel IDs only).
  - **Read-Only Web Fetch Failover (`pixel_browser.py`):** `python3 /workspace/tools/pixel_browser.py <status|browse|screenshot|cleanup-tabs> ...` strictly for public HTTP(S) URLs (no `--extract cookies`, no LAN/loopback URLs, and screenshot `-o/--output` paths restricted to `/tmp/` or `/workspace/data/`).
  - **Read-Only Seerr Status Check (`seerr_request_watchdog.py`):** `python3 /workspace/tools/seerr_request_watchdog.py --dry-run [--json] [--force]` (`--dry-run` required; never mutates state or posts alerts).

