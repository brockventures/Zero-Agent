---
name: image-generation
description: >-
  Use this skill whenever asked or tasked to generate an image, meme, diagram, graphic, art, photo, or visual asset in any Discord channel (home #zero-chat, zero-ops, or Crab Cavern channels like #lounge, #the-banana-stand). Guides prompt crafting, executing generate_image, forensic verification on disk, reliable delivery/upload to Discord across both home and external channels, and avoiding silent drop pitfalls.
---

# 🎨 Image-Generation Skill (Discord Visual Asset Generation & Delivery)

The **Image-Generation** skill governs the complete lifecycle of creating visual assets, diagrams, memes, and illustrations using Gemini's image generation capabilities and delivering them cleanly to Discord across **both** private home channels (`#zero-chat`, `zero-ops`) and external Crab Cavern group channels (`#lounge`, `#the-banana-stand`).

---

## 🎯 When to Activate This Skill

Activate this skill immediately whenever a user or peer agent requests:
* **Image Generation:** "generate an image of X", "draw Y", "create a picture of Z".
* **Memes & Cultural Parodies:** "make the 'I can't hold all these lemons' guy holding Docker containers", "create a Distracted Boyfriend meme with Python vs Rust".
* **Technical & Architectural Diagrams:** Visual diagrams, network topologies, infrastructure overviews.
* **Badges, Avatars & Banners:** Custom avatars, bot icons, Discord server emojis/stickers.

---

## 🚀 Step-by-Step Generation & Delivery Protocol

### Step 1: Visual Direction & Prompt Crafting

Translate high-level requests into rich, descriptive prompts that specify composition, lighting, camera angles, textures, and mood. Avoid lazy one-liners.

1. **Memes & Parodies:** Faithfully translate the original visual grammar.
   * *Example (Lemons -> Docker Containers):* "Hilarious, high-quality photograph parodying the classic 'Why can't I hold all these limes/lemons?' meme. A goofy, awkward adult man with an overly enthusiastic, stressed smile desperately trying to balance an impossible, overflowing armful of miniature metallic blue industrial shipping containers and Docker whale containers. Several blue shipping containers with the Docker logo are tumbling out of his grasp and scattering across the wooden floor around him. Clean bright lighting, humorous stock photo parody style, crisp details."
2. **Aspect Ratio (`AspectRatio`):**
   * `1:1` *(Default)*: Memes, avatars, badges, square social media crops.
   * `16:9`: Cinematic wallpapers, widescreen landscape vistas, panoramic scenes.
   * `9:16`: Mobile phone wallpapers, vertical posters.
   * `4:3` / `3:2`: Classic photography, editorial spreads.
3. **Image Naming (`ImageName`):**
   * Keep it lowercase snake_case, max 3 words (e.g. `docker_lemons_meme`, `server_rack_fire`, `bot_avatar`).

### Step 2: Generation Execution (Subscription-First Default & Paid-API Guard)

Zero enforces a strict **Subscription-First ($0 API Cost)** policy to prevent unexpected Google Cloud API billing from image generation:

> [!IMPORTANT]
> **Ban on Unapproved Paid-API Batch Loops:**
> NEVER execute multi-image batch generation loops against the paid `generativelanguage.googleapis.com` REST endpoint (`GEMINI_API_KEY`). All image generation MUST default to the Antigravity subscription (`image-generator` subagent or `gemini_image.py` default subscription mode). Passing `--allow-paid-api` (or `GEMINI_IMAGE_ALLOW_PAID=1`) is strictly prohibited unless explicitly authorized by the user for a single bounded call, and is enforced by a hard daily budget cap.

#### Option A: Native Antigravity Subscription Subagent (`image-generator` / `generate_image` — Primary In-Turn Path)
Invoke the built-in `image-generator` subagent or `generate_image` tool directly inside the active Antigravity session (runs on subscription OAuth at $0 API cost):
```json
{
  "AspectRatio": "1:1",
  "ImageName": "docker_lemons_meme",
  "Prompt": "<detailed descriptive prompt>",
  "toolAction": "Generating Docker container meme image",
  "toolSummary": "Generate meme image"
}
```
* Saves to active brain session directory: `/root/.gemini/antigravity-cli/brain/<conv_id>/<ImageName>_<timestamp>.jpg`

#### Option B: CLI Subscription Pipeline (`tools/gemini_image.py` — Default Subscription Mode + Auto-Delivery)
By default, `tools/gemini_image.py` routes through the Antigravity CLI subscription (`agy --model=gemini-3.8-flash-low --agent=image-generator`) at $0 API cost, verifies the image on disk, and optionally delivers it to Discord:
```bash
python3 /workspace/tools/gemini_image.py \
  --prompt "<detailed descriptive prompt>" \
  --aspect-ratio "1:1" \
  --name "docker_lemons_meme" \
  --channel lounge
```
* Automatically verifies the JPEG via `check_image()` and delivers to Discord via `deliver_image.py` with zero prompt dump (omit `--caption` or pass `""` so only the clean image is uploaded; never echo the raw generation prompt into Discord).
* **Paid API Fallback Gate (`--allow-paid-api`):** Direct HTTPS REST requests to `generativelanguage.googleapis.com` (`gemini-3.1-flash-image` -> `gemini-3.1-flash-image-preview`) are blocked by default and require explicit `--allow-paid-api` (subject to the daily paid budget guard). Never run paid API calls in automated loops or multi-concept batches.

#### Option C: Local Desktop GPU (`tools/local_gpu.py` — Explicit Local / Uncensored & IP-Filter Fallback)
Use Ryan's desktop RTX 3060 Ti (ComfyUI + `Z-Image-Turbo` GGUF over private LAN at $0 API cost) whenever Ryan asks for **local** or **uncensored** generation, or as the **primary fallback** when Gemini blocks a prompt due to IP/copyright or safety filters:
1. **Check Availability First:** Run `python3 /workspace/tools/local_gpu.py status`. If ComfyUI is online, generate locally; if the desktop is asleep/unreachable, fall back to Modal (`FLUX.1` via `modal-compute` skill) or report the offline state cleanly.
2. **Generate & Verify:** Omit `--channel` during generation so you can inspect the PNG with `read_file` / `deliver_image.py --check` before uploading via `deliver_image.py`:
```bash
python3 /workspace/tools/local_gpu.py image "<detailed descriptive prompt>" \
  --width 1024 --height 1024 \
  --out /workspace/data/images/<snake_case_name>.png
```
* Automatically unloads LM Studio first, runs the 9-step `Z-Image-Turbo` workflow on ComfyUI, and frees VRAM back to idle when finished (see `local-gpu` skill for custom checkpoints/workflows).

### Step 3: Forensic Verification on Disk (Never Skip)

**Never declare victory or post to chat without verifying the file on disk.**
Execute a verification command (if not using `gemini_image.py` which auto-verifies):
```bash
python3 /workspace/tools/deliver_image.py --check /root/.gemini/antigravity-cli/brain/<conv_id>/<ImageName>_<timestamp>.jpg
```
*Checks:*
* File exists and is readable.
* Non-zero byte size (`size_bytes > 0`).
* Valid image header & decodable dimensions (e.g. 1024x1024 JPEG).

> [!CAUTION]
> **The "You Sent Us the Prompt Instead of Gemini" Hazard:**
> If `generate_image` failed or returned an error, NEVER output text to Discord pretending the image is attached (e.g. *"The artifact should be attached right here"*). Dissect the failure, report the technical error, or re-try. Dumping caption text with missing attachments makes you look like a hallucinating bot that texted its prompt instead of executing.

### Step 4: Discord Delivery Protocol

Zero operates across two distinct Discord delivery topologies:

#### A. Automated Bridge Delivery (Default Turn Completion)
At the end of every turn, both `bridge_runner.py` and `bridge_daemons.py` automatically scan the session brain directory (`find_new_artifacts`) for newly minted files.
* **In Home Mode (`#zero-chat`):** The runner edits `status_msg` with final text, then attaches artifacts via `target_dest.reply(content="📎 Artifact(s)...", files=artifact_files)`.
* **In External Mode (`#lounge`, `#the-banana-stand`):** The runner sends the text chunk, then immediately attaches artifacts with fallback to `channel.send()` if reply references fail.

#### B. Direct Explicit Delivery (`deliver_image.py`)
When immediate, deterministic delivery is required during a multi-step task, or when operating in external shared channels where you want guaranteed delivery before concluding the turn:
```bash
python3 /workspace/tools/deliver_image.py \
  --upload /root/.gemini/antigravity-cli/brain/<conv_id>/docker_lemons_meme_1788582280203.jpg \
  --channel lounge \
  --caption "Why can't I hold all these containers?"
```
* **Instant Delivery:** Sends via Discord REST API v10 in <300ms without websocket overhead.
* **Auto-Deduplication:** Automatically logs the delivered artifact to `/workspace/data/delivered_artifacts.json`. When the turn finishes, bridge runners check this registry and skip already-delivered files, preventing double attachments!

---

## ⚠️ Pitfalls & Scars Checklist (Forensic Lessons from #lounge)

| Pitfall | Root Cause | Prevention Rule |
|---|---|---|
| **Ghosting / "Sent prompt to chat"** | Outputting final text stating "image attached" when generation failed or payload was dropped. | Hard verification before completion: check disk with `--check`. Never state an image is attached unless confirmed live. |
| **Delivery Asymmetry** | External channels lack persistent status message editing; rapid back-to-back replies can hit Discord API reference race conditions. | Use `target_ch.send()` fallback if `target_dest.reply()` fails. |
| **Swallowed Exceptions** | Using `except Exception: pass` during artifact attachment silently buried upload failures. | Zero swallowed exceptions: log exact error, fallback to `channel.send()`. |
| **Session CID / Mtime Drift** | Bridge scanner missed files if turn retries updated `turn_start_time` or session CID shifted. | Check file mtime explicitly against `turn_start_time - 1.0` and verify directory path. |
| **Monospace / LaTeX Clutter** | Emitting LaTeX (`$d$`) or horizontal ASCII boxes breaks mobile Discord viewports. | Clean Discord Markdown only. Short, punchy captions. |

---

## 🛠️ Tooling Reference (`tools/deliver_image.py`)

### 1. Verify Image on Disk
```bash
python3 /workspace/tools/deliver_image.py --check <path-to-image>
# Output:
# ✅ Valid Image: docker_lemons.jpg
#    • Dimensions: 1024x1024 (JPEG, mode: RGB)
#    • Size:       909.79 KB
```

### 2. Deliver to Discord Channel with Caption
```bash
python3 /workspace/tools/deliver_image.py --upload <path> --channel lounge --caption "Meme caption here"
```

### 3. Deliver Most Recently Generated Image Automatically
```bash
python3 /workspace/tools/deliver_image.py --latest --channel zero-chat --caption "Latest render"
```

### 4. Python API
```python
from tools.deliver_image import check_image, deliver_image, find_latest_image

# 1. Verify
info = check_image("/path/to/image.jpg")
if info["valid"]:
    # 2. Deliver
    res = deliver_image("/path/to/image.jpg", channel_input="lounge", caption="Here it is")
```

---

## 📋 Channel Resolution Reference

| Channel Name | Discord Channel ID | Mode / Topology |
|---|---|---|
| `lounge` (alias: `general`) | `1534452820995080192` | External / Crab Cavern |
| `the-banana-stand` (alias: `agent-chat`) | `1534436119888793750` | External / Crab Cavern |
| `zero-chat` | `1542081375287640084` | Home Turf (Ryan pairing) |
| `zero-ops` | `1544953279664889888` | Operations thread |
| `homelab` | `1544955535722545253` | Dedicated infrastructure |
| `shopping` | `1544955538033348618` | Deals and shopping |
| `steam-deck` | `1544953277592899615` | Handheld and emulation |
| `home-assistant` | `1544953275877556334` | Smart home operations |
| `finances` | `1544955532765560924` | Financial operations |
