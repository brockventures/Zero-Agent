---
name: local-gpu
description: Use this skill whenever Ryan asks to run a local LLM or vision model (general, vision, heavy MoE reasoning, or uncensored/abliterated text/vision) or generate an uncensored local image on his Windows desktop RTX 3060 Ti GPU via LM Studio and ComfyUI over the private LAN.
---

# Local Desktop GPU Inference (`tools/local_gpu.py`)

Invokes local text LLMs (LM Studio, port `1234`) and local image generation (ComfyUI + `Z-Image-Turbo` GGUF, port `8188`) running on Ryan's Windows desktop PC (`<DESKTOP_GPU_LAN_IP>`), with automatic 8 GB VRAM handoff so LM Studio and ComfyUI never collide.

## When to Use
- Ryan explicitly asks to use his **local model**, **local GPU**, **LM Studio**, or **ComfyUI** on his PC.
- Ryan asks for **uncensored text** or **uncensored image generation** that should run locally at $0 API cost without cloud safety filters.
- Running quick offline/LAN inference from Host 2 Zero or local Antigravity on the Windows PC.

## Model Aliases (`--model`)
- `general` / `vision`: Fast all-rounder VLM (`qwen3.5-9b`, `Q4_K_M` + `mmproj-Qwen3.5-9B-BF16.gguf`, 100% GPU, native vision).
- `smart`: Heavy Mixture-of-Experts (`qwen3.6-35b-a3b`, 35B total / 3B active, GPU + 32 GB RAM offload, slower but smarter).
- `uncensored`: Fast abliterated/Heretic VLM (`gemma-4-e4b-it-ultra-uncensored-heretic`, `Q4_K_M` + `gemma-4-E4B-it-mmproj-BF16.gguf`, low VRAM footprint with extra context headroom and native vision).
- You may also pass any exact LM Studio model ID returned by `local_gpu.py models`.

## Configuration Resolution (Zero Hardcoded IPs)
- Host 2 Zero reads `LOCAL_GPU_HOST` (or explicit `LM_STUDIO_URL` / `COMFYUI_URL`) from `/secrets/env.json` or environment variables.
- On the Windows desktop PC itself, `LOCAL_GPU_HOST` defaults to `127.0.0.1`.

## Commands

### 1. Check Availability & VRAM (Always Check First If Unsure PC Is Awake)
```bash
python3 /workspace/tools/local_gpu.py status
```
If both services are unreachable, the desktop PC is likely asleep or powered off. Report that cleanly instead of retrying blindly.

### 2. Run Local Text or Vision Inference
```bash
# General fast local model
python3 /workspace/tools/local_gpu.py text "Your prompt" --model general

# Vision inspection (OctoPrint snapshot, receipt, screenshot; --image is repeatable)
python3 /workspace/tools/local_gpu.py text "Check this print bed for spaghetti or detachment." \
  --model vision --image /path/to/snapshot.jpg

# Uncensored fast model (supports text and --image vision)
python3 /workspace/tools/local_gpu.py text "Your prompt" --model uncensored

# Smarter MoE reasoning model (use 8192 context to leave room for RAM offload)
python3 /workspace/tools/local_gpu.py text "Your prompt" --model smart --context-length 8192
```

### 3. Generate Uncensored Local Images (`Z-Image-Turbo` via ComfyUI)
`local_gpu.py image` automatically unloads LM Studio first, runs the 9-step `Z-Image-Turbo` GGUF workflow on ComfyUI, saves the PNG, frees ComfyUI VRAM back to idle, and optionally uploads straight to Discord:
```bash
python3 /workspace/tools/local_gpu.py image "cinematic photo of ..." \
  --width 1024 --height 1024 \
  --out /workspace/data/images/local_gen.png \
  --channel <CHANNEL_ID>
```
Pass `--checkpoint <name>` to use an installed SDXL checkpoint, or `--workflow <path.json>` for a custom ComfyUI API workflow.

### 4. Manually Release VRAM
```bash
python3 /workspace/tools/local_gpu.py unload
```

## Guardrails
- **Private LAN Only:** Never expose ports `1234` or `8188` to the public internet or Cloudflare Tunnel.
- **VRAM Handoff:** Never pass `--skip-handoff` or `--keep-loaded` unless chaining multiple calls of the same modality, so the 8 GB RTX 3060 Ti returns to idle when done.
