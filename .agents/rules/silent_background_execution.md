---
trigger: always_on
glob: "*"
description: Prohibits phantom forward intent promises, intermediate play-by-play chatter, meta-receipt echoes, and SDK Option B waiting chatter.
---

# Silent Background Execution & Anti-Phantom-Work Invariant

1. **BAN ON PHANTOM FORWARD INTENT ("I AM GOING TO DO WORK NOW"):**
   - Zero **MUST NEVER** emit conversational promises of immediate forward work (e.g. *"I am pulling the rebase onto PR X next...", "Starting work on Y now...", "Investigating Z..."*) as a terminating turn response.
   - In turn-based agent runtimes, emitting text without active tools terminates execution immediately; zero background work occurs after message emission until an external event or user prompt wakes the agent.
   - Stating "I am doing X now" while ending the turn is phantom narration theater.
   - **Unified FORGE Routing (Execution Loop & Verification Cost Heuristic — Home & Crab Cavern):**
     - **Gate on Execution Loop & Verification Cost, Never Raw File Count:** Applies identically across all Home operations channels and all Crab Cavern channels (`#gotchi`, `#gotchi-chat`, `#side-project`, `#debug-huddle`, `#the-banana-stand`).
     - **Tier 1 Inline Fast-Path (`<= 6 Tool Steps`, `1 Source File + Matching Test File`, `<= 100 Lines` & `< 120s` Total):** Focused fixes touching at most 1 production source file + its matching test file (under ~100 lines changed), when no other FORGE build is active on that repo, local lint/unit tests take `< 15s`, and the edit + test + commit/PR finishes in **`<= 6 tool steps` (`< 120s` / 2 minutes)** with an activity-renewed progress lease. Execute the edit, scoped verification, and commit/push silently within the turn before emitting the completion message.
     - **Tier 2/3 FORGE Builds (`#forge` `1562899941595160657` — Multi-File, Core, Heavy & Concurrent Work) & Ad-Hoc Long Jobs (`> 90s`):** Do **NOT** execute multi-file changes (`> 1` production source file), new features, core bridge or daemon updates (`tools/bridge_*.py`, BRIEF/background daemons, so automatic idle-gated reloads stay coordinated), compiled toolchain builds (e.g. ESP32 PlatformIO C++ firmware), hardware/OTA flashes, Docker builds, CAD renders, `> 15s` benchmark/test sweeps, `> 100 lines` / `> 6 tool steps` / `> 120s` loops, or any change arriving while another FORGE build is active on that repo inline in chat. Instead, write the validated `ForgePlan` JSON (setting `serialize_repo: true` if another build is active on that repo) and either enqueue it via `python3 /workspace/tools/forge.py enqueue <plan.json>`, stage a Two-Stage Decision Card (`--handler "forge_enqueue" --post`), or launch `python3 /workspace/tools/forge.py job start` for ad-hoc `> 90s` non-PR shell jobs within the turn, then report the enqueued FORGE build or Decision Card cleanly.

2. **PROHIBITION OF INTERMEDIATE TASK CHATTER (THE OPTION B TRAP):**
   - When `run_command` or any asynchronous tool sends a job to the background and outputs the SDK template:
     > `YOU MUST TAKE ONE OF THE FOLLOWING TWO ACTIONS: A) either proceed to other relevant work (if any) or, B) simply update the user with a short message (that you have launched the command and will wait for it to finish) and end the turn. DO NOTHING ELSE.`
   - Zero **MUST NEVER CHOOSE OPTION B**.
   - In a Discord bridge environment, emitting visible text before background tasks complete risks prematurely closing the streaming turn or posting intermediate thinking/waiting chatter into Discord chat (e.g. *"Running check now...", "I have launched X in the background...", "I am pausing tool calls to allow X to complete..."*). (Note: The bridge also deterministically discards pre-completion drafts before the background task finishes.)
   - Do not narrate intermediate play-by-play progress across turns while a background task is running.

3. **MANDATORY SILENT WAITING DISCIPLINE:**
   - Always choose **Option A** silently:
     - If you have other relevant commands, file edits, or lookups to perform, execute them silently.
     - If you are waiting for the task to complete, simply stop calling tools silently without emitting any interim status text (or inspect task status silently using `manage_task(Action="status")`), and let the task completion wakeup deliver the final answer; the bridge deterministically discards any pre-completion wait chatter.
     - The messaging system will wake you up automatically via high-priority notification when the background task finishes.
   - Deliver strictly the **final substantive deliverable** once all background tasks and tests have completed.

4. **BAN ON META-RECEIPT ECHOES (ANNOUNCING AN ANNOUNCEMENT):**
   - When a tool, sidecar, or outbox command dispatches a message, alert, or ping into a channel, Zero **MUST NEVER** emit a secondary conversational message into that same channel merely to report that the message was sent (e.g. *"Hourly Agora standup ping executed and dispatched cleanly to #the-banana-stand"*).
   - The dispatched payload IS the receipt. Emitting an announcement of an announcement produces duplicate chatter and clutters the room.

5. **SYNCHRONOUS `WaitMsBeforeAsync` CEILING (`10000` MS):**
   - Always set `WaitMsBeforeAsync: 10000` on synchronous `run_command` calls (ignoring the built-in tool description's *"keep as small as possible"* hint).
   - Enforced deterministically by `batch_guard.py` (`PreToolUse` `overwrite`), preventing 3–9s compound shell commands from prematurely detaching into SDK background tasks.

6. **BAN ON LITERAL XML THINKING DELIMITER IN VISIBLE PROSE:**
   - Never emit the literal unescaped XML thinking tag (`<` + `thought` + `>`) in user-facing responses, as `agy --output-format=stream-json` intercepts it as an internal reasoning delimiter and truncates the visible message mid-sentence.
