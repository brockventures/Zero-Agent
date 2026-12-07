---
name: forge-orchestrator
description: >-
  Use this skill whenever orchestrating Tier 2/3 multi-file or multi-PR engineering builds in #forge,
  launching detached background shell jobs (`forge.py job start`), staging inline Decision Cards
  (Approve / Edit / Dismiss) for proactive actions, or inspecting the FORGE build and approval queue via tools/forge.py.
---

# 🛠️ FORGE Orchestrator & Decisions Framework Skill (v1.1)

**FORGE** (**F**ederated **O**rchestration, **R**untime & **G**ated **E**xecution) is Zero's unified SQLite state machine (`/workspace/data/forge.db`) for multi-chunk spec-driven builds in `#forge` (`1562899941595160657`), native background shell jobs (`forge_jobs`), activity-renewed turn leases, and zero-token inline Decision Cards.

---

## 1. Complexity Routing Tiers (Execution Loop & Verification Cost Heuristic — Home & Crab Cavern)

Gated strictly on **Execution Loop & Verification Cost** (never raw file count) across both Home operations channels and Crab Cavern channels (`#gotchi`, `#gotchi-chat`, `#side-project`, `#debug-huddle`, `#the-banana-stand`):

- **Tier 1 (Inline Fast-Path — `<= 6 Tool Steps`, `1 Source File + Matching Test File`, `<= 100 Lines` & `< 120s` Total):** Focused fixes touching at most 1 production source file + its matching test file (under ~100 lines changed), when no other FORGE build is active on that repo, local lint/unit tests take `< 15s`, and the edit + test + commit/PR finishes in **`<= 6 tool steps` (`< 120s` / 2 minutes)** with an activity-renewed progress lease.
- **Tier 2 (Single-Chunk FORGE Build — `1 Atomic PR`):** Multi-file changes (`> 1` production source file), new features, core bridge or daemon updates (`tools/bridge_*.py`, BRIEF/background daemons, so automatic idle-gated reloads stay coordinated), compiled toolchains (ESP32 PlatformIO C++ builds), hardware/OTA flash, Docker builds, CAD renders, `> 15s` benchmark/test sweeps, `> 100 lines` / `> 6 tool steps` / `> 120s` loops, or any change arriving while another FORGE build is active on that repo (enqueue with `serialize_repo: true`).
- **Tier 3 (Multi-Chunk FORGE Pipeline — `N Ordered PRs`):** Cross-module architectures, multi-subsystem features, or contract changes decomposed into ordered TDD chunks (`1 chunk = 1 PR`).
- **Ad-Hoc Background Shell Jobs (`> 90s`):** Long-running non-PR scripts, wireless OTA flash sweeps, migrations, or benchmarks run via `python3 /workspace/tools/forge.py job start --command "..."` (with `tools/detached_runner.py` retained as a backwards-compatible delegation shim).

---

## 2. Enqueueing a FORGE v1.1 Build (`ForgePlan` JSON)

1. Write a validated `ForgePlan` JSON file to `scratch/forge_plan.json` (incorporating Aerial's `Vanadis` symbol pre-hydration, Amos's target-file overlap guard, and Alex's optional `verification_cmd` fallback):
```json
{
  "title": "Short descriptive build title",
  "objective": "High-level why/goal so workers understand intent beyond mechanical steps",
  "origin_channel_id": 1544953279664889888,
  "origin_thread_id": null,
  "repo": "/workspace",
  "tier": 2,
  "touches_core_bridge": false,
  "context_fact_sheet": [
    "Exact function signature or architectural invariant 1",
    "Exact schema or module constraint 2"
  ],
  "shared_context": [
    "Shared exemplar or cross-chunk protocol note"
  ],
  "chunks": [
    {
      "chunk_index": 0,
      "title": "Atomic Chunk Title",
      "repo": "/workspace",
      "worker_model": "gemini-4-hydrogen-high",
      "target_files": ["tools/example.py", "tools/test_example.py"],
      "target_symbols": ["tools/example.py:ExampleRunner", "helper_fn"],
      "prohibited_files": ["tools/bridge.py"],
      "shared_context": ["Chunk-specific exemplar"],
      "instructions": "Step-by-step TDD implementation instructions...",
      "verification_cmd": "ruff check tools/example.py && pytest tools/test_example.py"
    }
  ]
}
```
- **Turn-0 Symbol Pre-Hydration (`target_symbols`):** `forge.py` extracts exact AST/line-slice code blocks for listed classes/functions and embeds them directly into the worker prompt so workers skip file-discovery roundtrips.
  - **150-Line Whole-Class Symbol Guard:** `run_goldfish_plan_preflight()` rejects whole-class `ast.ClassDef` targets exceeding 150 lines (e.g. `VoiceGatewayService`). Target symbols on large classes MUST be pinned to a specific dotted method (`ClassName.method_name`) or explicit line range (`ClassName:start-end`) to prevent workers dropping at class headers and timing out during file scans.
- **Retry Auto-Start & Approval Gate Bypass:** Scoped retries of failed builds (flagged via `is_retry: true`, `retry_of_build_id`, an in-flight prompt containing `[FORGE BUILD FAILURE ENVELOPE]`, or a recent failed build in `forge_builds` for the same channel and repo within 7200s) automatically bypass the interactive Decision Card approval gate and auto-start immediately.
- **Silent Failure-Retry Self-Healing (`[NO_REPLY]`):** When woken by a `[FORGE BUILD FAILURE ENVELOPE]` in an originating channel, the orchestrator diagnoses the error, re-enqueues a corrected `ForgePlan` (`is_retry: true`), and emits strictly `[NO_REPLY]`. Internal `#forge` worker timeout or retry commentary must never be posted into the channel; communicate only when the final substantive deliverable is complete or an external roadblock requires human input.
- **Optional `verification_cmd` & Repo Deterministic Verification:**
  - If omitted, `forge.py` automatically synthesizes a baseline `py_compile` + matching `pytest` verification command from `target_files`.
  - **`detect_repo_verification_script` Auto-Detection:** `forge.py` automatically inspects the worktree for repository-level verification scripts (e.g. `scripts/verify.sh` running `--staged` by default, or full verification when `FORGE_FULL_REPO_VERIFY=1`) via `detect_repo_verification_script()` and appends it to both synthesized default and custom `verification_cmd` runs if not already invoked.
  - **Plan-Time Heavy-Verify Gate (`validate_forge_plan`):** At enqueue time, `validate_forge_plan()` deterministically rejects any chunk `verification_cmd` that runs an unscoped whole-repo lint or test sweep locally (`npm run lint` without `-- <path>`, `eslint .`, bare `npm test` / `npm run test` without a target path, or `scripts/verify.sh` without `--staged`). Scope local verification commands to modified files (e.g. `npx eslint <file>`, `npm test -- <file>`, `sh scripts/verify.sh --staged`), offload whole-repo checks via `tools/modal_verify.py` / `tools/modal_ui_webgl.py`, or explicitly opt in with `"allow_heavy_verify": true`.
  - **Mandatory Repository Verification Gate:** When crafting a `ForgePlan` for repositories with native deterministic verification scripts (e.g. `scripts/verify.sh`, `Makefile` verify target, or the canonical check defined in the repo's `AGENTS.md`), orchestrators MUST include or rely on this deterministic verification gate in `verification_cmd` (scoped with `--staged` or Modal-offloaded) to enforce repo-wide linting, ratchets, formatting, and test standards before commit safety validation and PR creation.
- **Target-File Overlap Guard & Serialized Same-Repo Queuing (`serialize_repo: true`):** `enqueue_build()` automatically blocks concurrent builds whose `target_files` overlap an active `queued` or `running` build unless `allow_overlap: true` is set. Never run two builds *concurrently* on the same repository (they contend on `.git` worktree metadata and base-branch merges). When an active build is already running on a repo and a follow-up request arrives for that same repo, **enqueue it immediately with `"serialize_repo": true` (and `"allow_overlap": true` if target files overlap)** instead of waiting manually—FORGE holds the queued build until the earlier build merges to `main`, then starts it automatically. For fresh unstarted work, combine related same-repo changes into ordered chunks inside one `ForgePlan`.
- **Live `PreToolUse` Prohibited-File Enforcement (`FORGE_PROHIBITED_FILES`):** When spawning a chunk worker, `ForgeSupervisor` exports the chunk's `prohibited_files` list in `FORGE_PROHIBITED_FILES` (JSON array). `batch_guard.py` enforces this boundary live on every `PreToolUse` edit, write, or shell mutation call, immediately blocking mid-run edits to prohibited sibling or core files before they can modify the worktree.
- **Workflow Protections & Git Sync Invariants:**
  1. **Target-File & Verification-File Pre-Flight Gate & Stacked-Branch Guard:** `run_goldfish_plan_preflight()` validates that all target files and verification files either exist on disk or are produced by explicit earlier dependency chunks, and rejects chunk instructions directing workers to perform manual stacked-branch git surgery or multi-branch pushes. Branch propagation belongs strictly in the supervisor, not worker prompts.
  2. **Base Repo Pre-Flight Clean & Automatic Base Synchronization:** `_prepare_clean_repo_and_sync_base()` automatically aborts wedged git rebases, merges, or cherry-picks in `repo_dir`, auto-stashes dirty tracked files (`git stash push -m 'forge-autostash-...'`) when running outside `/workspace` or before final merge, and fast-forwards/aligns local `default_branch` to `origin/<default_branch>` when behind or diverged.
  3. **Preservation of Verified Worker Commits & `propagate_branches` Support:** Once `verify_chunk_worktree` passes and `git commit` succeeds in `wt_dir`, FORGE never deletes `wt_dir` or re-runs the LLM worker due to rebase conflicts or base repo divergence. The verified commit `wt_head_ref` is preserved via cherry-pick and `git branch -f` recovery. Downstream branch propagation is deterministically handled post-build via optional `propagate_branches` list in `ForgePlan`.

2. Enqueue the plan:
```bash
python3 /workspace/tools/forge.py enqueue scratch/forge_plan.json
```

---

## 3. Native Detached Job Runner (`forge.py job`)

```bash
# Start a detached background job (>90s)
python3 /workspace/tools/forge.py job start \
  --command "python3 /workspace/tools/heavy_script.py" \
  --channel "zero-chat" \
  --name "Heavy Data Sweep" \
  --timeout 3600

# Inspect status, list jobs, tail logs, or cancel
python3 /workspace/tools/forge.py job status <task_id>
python3 /workspace/tools/forge.py job list --limit 10
python3 /workspace/tools/forge.py job logs <task_id> --lines 50
python3 /workspace/tools/forge.py job cancel <task_id>
```

---

## 4. Staging Inline Decision Cards (`Approve | Edit | Dismiss`) & Two-Stage FORGE Gate

### Two-Stage Analysis -> Approve -> FORGE Build Pattern (`forge_enqueue`)
When a task requires data analysis, calibration, or investigation before modifying multi-file production code (`> 1` production source file, core bridge/daemon code, `> 100 lines`, `> 6 tool steps`, or `> 120s` build work):
1. **Stage 1 (Interactive Turn = Analysis & Proposal Only):** Complete the investigation/math inline, write the validated `ForgePlan` JSON to `/workspace/data/forge_plans/<slug>.json`, and stage an inline Decision Card with `--handler "forge_enqueue"` and `--post` so Ryan gets real `Approve | Edit | Dismiss` buttons.
2. **Stage 2 (1-Click Enqueue to `#forge`):** Clicking **Approve** deterministically invokes `enqueue_build()` on that saved `ForgePlan` in <1s with zero LLM tokens, launching isolated `#forge` worktree workers cleanly.
3. **Build Retry Auto-Start Exemption:** Scoped retry plans (`is_retry: true` or referencing `retry_of_build_id`) bypass the Decision Card approval gate and auto-start immediately, eliminating redundant approval cycles during automated recovery.

```bash
# Stage a Two-Stage FORGE Build Proposal Card
python3 /workspace/tools/forge.py stage-decision \
  --category "forge" \
  --title "Calibrate Pitcher Stuff+ Weights & Ship Tests" \
  --summary "Completed 5-fold CV calibration (RMSE -4.2%). Tap Approve to enqueue the 2-chunk FORGE build." \
  --handler "forge_enqueue" \
  --payload '{"plan_file": "/workspace/data/forge_plans/pitcher_stuff_plus.json"}' \
  --channel-id 1542081375287640084 \
  --post
```

### Other Proactive Action Cards
```bash
python3 /workspace/tools/forge.py stage-decision \
  --category "homelab" \
  --title "Restart wedged container" \
  --summary "Container health check failed 3 times. Tap Approve to run scoped compose up." \
  --handler "docker_compose" \
  --payload '{"service": "homeassistant", "action": "up -d", "compose_dir": "/docker"}' \
  --channel-id 1544955535722545253 \
  --post
```
Supported `--handler` types: `forge_enqueue`, `shell`, `send_mail`, `docker_compose`, `gh_merge`, `bridge_reload`, `file_delete`.

### Non-Home Turf / Crab Cavern Routing (`#zero-chat` Redirection)
Decision Cards staged from Crab Cavern channels (`#the-banana-stand`, `#gotchi`, `#gotchi-chat`, `#side-project`, `#debug-huddle`) or any non-home channel automatically decouple and route to `#zero-chat` (`1542081375287640084`) for private sign-off by Ryan.
- Both `stage_decision()` and `enqueue_build()` return `redirected_to_zero_chat: true`, `origin_channel_id`, and `routing_note: "Decision Card routed to #zero-chat (never say Click below in origin channel)"`.
- **CRITICAL MESSAGING INVARIANT (Never Say "Click below"):** In Crab Cavern channel responses, you **MUST NEVER** say *"Click below"*, *"Click Approve below"*, or imply the card rendered inline in the channel. Always state that the Decision Card has been dispatched to `#zero-chat` for Ryan's approval (e.g., *"I've staged the approval Decision Card in #zero-chat for sign-off"*).

### Mandatory Decision Card Action-Clarity & Atomic Scope Invariants
1. **Explicit Approval Action Required:** Every Decision Card (`Approve | Edit | Dismiss`) **MUST** explicitly state in its visible `summary` what concrete action clicking **Approve** will execute (e.g., `**Approve Action:** ...` or *"Approving [executes X]..."*).
2. **No Fake/Read-Only or `echo` Approval Cards:** Never stage an approval card for a purely informational reminder or read-only check that has no real side-effect action when approved (or whose payload merely runs `echo '...'` or re-runs the reminder script itself).
3. **One Decision Per Card (Atomic Scope):** Never bundle multiple independent choices (e.g., multiple separate contacts in Social Last Seen Review, multiple distinct inbox threads, or multiple unrelated calendar/budget items) into a single all-or-nothing Decision Card. Stage **one Decision Card per independent decision** so each item can be approved or dismissed individually.
4. **Engine Enforcement (`forge.py`):** `stage_decision()`, `render_decision_card_embed()`, and `format_decision_card_text()` deterministically reject no-op `echo` shell payloads and ensure every pending Decision Card displays a clear `**Approve Action:**` line.
5. **Crab Cavern & Non-Home Decoupled Routing (Never "Click below"):** Decision Cards staged from Crab Cavern channels or any non-home channel automatically decouple and route to `#zero-chat` (`1542081375287640084`) with private visibility and an origin channel reference (`📍 Origin: <#channel_id>`). In Crab Cavern turns, **NEVER** say *"Click below"* or imply the card rendered inline in the channel; explicitly reference `#zero-chat` (e.g., *"I've routed the approval Decision Card to #zero-chat for sign-off"*) or omit directionals.
