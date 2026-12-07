---
trigger: always_on
glob: "*"
description: Enforces tool roundtrip minimization, broad-slice file reads, and deterministic batch execution.
---

# Tool Roundtrip Minimization & Batch Execution Invariant

## Hard Constraints:

1. **Full-File & Broad-Slice Reading (Ban 50-Line Slicing):**
   - `view_file` natively supports loading up to **800 lines** in a single call.
   - **NEVER** inspect files in small 30–60 line sequential slices. Omit `StartLine` and `EndLine` for files under 800 lines to load in one shot.
   - For larger files, inspect targeted logical sections in wide blocks (300–800 lines).

2. **Multi-File Diagnostic Batching (Scratch Scripts First):**
   - When diagnosing issues across multiple files, **NEVER** run serial chains of `view_file` or single-line `cat`/`grep`/`ls` across 4+ files.
   - Bundle multi-file inspections, AST checks, regex searches, or log triages into a single Python scratch script in `scratch/` and execute via `run_command`.

3. **Compound Shell Commands:**
   - Single-line bash inspection commands (`cat`, `ls`, `grep`, `docker ps`, `uptime`) must be bundled using `&&`, `;`, or compound one-liners rather than fired in individual serial calls.

4. **Multi-Edit Batching:**
   - Avoid long serial chains of `replace_file_content` on the same file. Use `write_to_file` with `Overwrite: true` or a script for extensive changes. Always run tests after edits before chaining further replacements.

5. **Targeted Pytest & Path-Gated Verification (Ban Unscoped Full-Suite Runs & Backend Linting on Frontend Diffs):**
   - In Tier 1 inline turns (`<120s`) and `#forge` worker turns, **NEVER** run unconstrained full repository test suites (bare `pytest` or `pytest tests/`) or whole-repo static analyzers (`./scripts/verify.sh --lint-only`, `golangci-lint`, `deadcode`) locally.
   - **Path-Gated Stack Verification:** When a change only touches frontend files (`web/`, `.ts`, `.tsx`, `.css`), run ONLY scoped frontend checks (`npm test`, `eslint`, `tsc`) and **NEVER** invoke Go/backend linters or `verify.sh` without `--staged` (and only run `--staged` after `git add`).
   - **Modal Offload for Heavy Compiles & Static Analysis (Go, Android Gradle/DEX, WebGL/3D & Multi-Target Builds):** Whenever running heavy compilation or whole-program analysis—including Go static analysis (`golangci-lint`, `deadcode`, full `verify.sh` via `tools/modal_verify.py`), Android/Wear OS Gradle + Kotlin/D8 DEX APK compiles (`gradlew assemble*`), headless Chromium WebGL/3D renders, or any build consuming `>1 GB` RAM or `>60s` CPU—ALWAYS offload execution to Modal cloud compute (`8 vCPUs, 32 GB RAM`) with persistent Modal Volume caches so Host 2 NAS CPU, RAM, and disk I/O are never exhausted.
   - **Plan-Time Heavy-Verify Gate (`validate_forge_plan`):** FORGE deterministically rejects plans at enqueue time if any chunk `verification_cmd` invokes an unscoped whole-repo lint or test sweep locally (`npm run lint` without `-- <path>`, `eslint .`, bare `npm test`, or `scripts/verify.sh` without `--staged`). Scope `verification_cmd` to modified files (`npx eslint <file>`, `npm test -- <file>`, `sh scripts/verify.sh --staged`), offload via `tools/modal_verify.py` / `tools/modal_ui_webgl.py`, or explicitly set `allow_heavy_verify: true`.
   - **ALWAYS** scope test execution strictly to the relevant test file or function under test (`pytest tests/test_feature.py`). Rely on CI for full matrix regressions.

6. **Unified FORGE Routing (Execution Loop & Verification Cost) & One-Shot Git Batching:**
   - **Gate on Execution Loop & Verification Cost (Never Raw File Count — Home & Crab Cavern):** Delegate to `#forge` (`python3 /workspace/tools/forge.py enqueue <plan.json>` or stage a `forge_enqueue` Decision Card) whenever a task involves multi-file changes (`> 1` production source file), new features, core bridge or daemon updates (`tools/bridge_*.py`, BRIEF/background daemons, so automatic idle-gated reloads stay coordinated), a compiled toolchain (ESP32 PlatformIO firmware), hardware/OTA flash, Docker build, CAD render, `> 15s` benchmark/test sweep, `> 100 lines` / `> 6 tool steps` / `> 120s` loops, or any change arriving while another FORGE build is active on that repo (enqueue with `serialize_repo: true`).
   - **Tier 1 Inline Fast-Path (`<= 6 Tool Steps`, `1 Source File + Matching Test File`, `<= 100 Lines` & `< 120s` Total) & `#forge` Workers:** Stay inline ONLY for focused fixes touching at most 1 production source file + its matching test file (under ~100 lines changed), when no other FORGE build is active on that repo, local lint/unit verification takes `< 15s`, and the edit + test + git lifecycle finishes in **`<= 6 tool steps` (`< 120s`)** with an activity-renewed progress lease. When staging, committing, pushing, and opening pull requests, **NEVER** execute serial micro-tool calls (`add` -> `commit` -> `push` -> `pr`). **ALWAYS** bundle the git lifecycle into a single compound shell command:
     `git add <files> && git commit -m "<msg>" && git push -u origin <branch> && gh pr create --title "<title>" --body "<body>"`.
   - **Serialize Follow-Up Builds on the Same Repository (`serialize_repo: true`):** Never run overlapping builds *concurrently* on the same repository (concurrent builds contend on shared `.git` worktree metadata, base-branch syncs, and cherry-pick merges). When a build is already running on a repo and a follow-up task arrives for that same repo, **do NOT wait manually for it to finish**—enqueue the follow-up plan immediately with `"serialize_repo": true` (and `"allow_overlap": true` if it touches overlapping target files) so FORGE queues it safely behind the active build and starts it automatically after the first build merges. For fresh work not yet started, combine related same-repo changes as ordered chunks inside one `ForgePlan`.
   - **Live `PreToolUse` Prohibited-File Boundary Enforcement (`FORGE_PROHIBITED_FILES`):** FORGE chunk workers receive their chunk's `prohibited_files` list in `FORGE_PROHIBITED_FILES`, and `batch_guard.py` enforces this boundary live at `PreToolUse` time by blocking any edit, write, or shell file mutation targeting a prohibited path before it lands in the worktree.

7. **Conversational & Deliberation Zero-Tool Fast-Path:**
   - When responding to pure conversational, opinion, strategy, design feedback, or consensus prompts that do not require live file edits or diagnostics, **ZERO** tool calls should be made. Deliver the response in a single inference pass.
8. **Compound Verification & Pre-Flight One-Liners:**
   - Instead of running linters, test suites, and git status across separate tool steps, bundle pre-flight checks into a single compound shell command:
     `ruff check <path> && pytest <test_path> && git status -s`
   - Never stage or push until compound verification passes cleanly.

9. **Bundled Failure Diagnostics:**
   - When a test, command, or script fails, **NEVER** conduct serial investigative probing (e.g. check error -> view file -> check logs -> view another file).
   - Bundle diagnostics into a single scratch script in `scratch/` or a compound bash command that extracts stderr, inspects the failing line range, and checks process or log state in one shot.

10. **Post-PR Compaction Discipline:**
   - Every completed PR marks the end of an isolated working memory cycle. Compact or recycle the session immediately upon PR merge/closure per `.agents/rules/autonomous_github_management.md` to prevent cumulative token ballooning on subsequent tool turns.

11. **One-Shot Remote SSH & Multi-Command Batching (`nas_config.run_ssh`):**
   - **NEVER** execute serial SSH roundtrips (`nas_config.run_ssh` or `ssh`) to inspect multiple line slices, files, or database tables on Host 1 or remote hosts.
   - **ALWAYS** bundle remote inspections, config edits, and API reloads into a single self-contained Python script (using base64 payload execution for remote scripts to avoid shell-quoting syntax errors) and run it in a single tool call.

12. **Home Assistant Recorder SQLite Lock & Index Fast-Path (`home-assistant_v2.db`):**
   - **Prefer REST API first:** For current entity states or recent history, query the Home Assistant REST API (`/api/states/<entity_id>` or `/api/history/period/...`) via `HA_BASE_URL` and `HA_ACCESS_TOKEN` in `/secrets/env.json` instead of opening `home-assistant_v2.db` over SSH.
   - **Read-Only + Busy Timeout + Indexed Bounds:** When direct SQLite querying of `home-assistant_v2.db` is required, **ALWAYS**:
     1. Open in immutable/read-only mode (`file:$NAS_DOCKER_ROOT/homeassistant/config/home-assistant_v2.db?mode=ro` or `sqlite3 -readonly -cmd ".timeout 3000"`) so Home Assistant's recorder write transactions never block the query for minutes.
     2. Filter on indexed columns (`s.metadata_id = (SELECT metadata_id FROM states_meta WHERE entity_id = '...')` and `s.last_updated_ts > <epoch>`) and **NEVER** apply unindexed `CAST(s.state AS REAL)` filters without a tight `last_updated_ts` lower bound.

13. **Conversational Flagship Subagent Escalation (`#zero-chat` & `#lounge` — Argon Low → Medium/Pro):**
   - Because `#zero-chat` (`1542081375287640084`) and `#lounge` (`1534452820995080192`) run on **Gemini 4 Argon (Low)** (`gemini-4-argon-low`) for fast first-token latency on everyday chat, whenever a prompt in either channel requires deep multi-step reasoning, architectural tradeoffs, complex log/state synthesis, or non-trivial debugging that doesn't warrant a full `#forge` build, delegate the heavy reasoning step via `invoke_subagent(TypeName="research", Model="pro", ...)` (or `TypeName="self", Model="pro"`) and synthesize the result concisely for the user.

*Note: Enforced deterministically by `batch_guard.py`.*
