#!/usr/bin/env python3
"""
local_gpu.py - LAN & Local Client for Desktop GPU Inference (LM Studio + ComfyUI).

Allows both Zero (Host 2 NAS / Discord) and Antigravity (local Windows PC) to invoke:
  - Text LLMs via LM Studio's OpenAI-compatible API (default port 1234)
  - Image generation via ComfyUI's REST API (default port 8188)

Handles automatic 8GB VRAM handoff between LM Studio and ComfyUI so the two runtimes
never collide, and resolves host addresses dynamically via environment variables or
/secrets/env.json (never hardcoding private LAN IPs in tracked code).
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_LM_PORT = 1234
DEFAULT_COMFY_PORT = 8188

MODEL_ALIAS_DEFAULTS = {
    "general": "qwen3.5-9b",
    "vision": "qwen3.5-9b",
    "smart": "qwen3.6-35b-a3b",
    "uncensored": "gemma-4-e4b",
}


def _detect_image_mime(path: Path, raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def encode_image_input(image_ref: str) -> str:
    """Convert a local image file path into a base64 data URL, or pass through http(s)/data URLs."""
    ref = image_ref.strip()
    if ref.startswith(("http://", "https://", "data:")):
        return ref
    path = Path(ref)
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")
    raw = path.read_bytes()
    mime = _detect_image_mime(path, raw)
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def build_user_content(prompt: str, images: list[str] | None = None) -> str | list[dict[str, Any]]:
    """Build OpenAI chat user message content for text-only or multimodal vision prompts."""
    if not images:
        return prompt
    parts: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for img in images:
        parts.append({"type": "image_url", "image_url": {"url": encode_image_input(img)}})
    return parts


def _load_secrets_env() -> dict[str, Any]:
    candidates = [Path("/secrets/env.json")]
    try:
        candidates.append(Path.home() / ".zero" / "local_gpu.json")
    except RuntimeError:
        pass
    for candidate in candidates:
        if candidate.exists():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                continue
    return {}


def resolve_endpoints() -> tuple[str, str]:
    """Resolve (lm_studio_base_url, comfyui_base_url) from env or secrets, defaulting to localhost."""
    secrets = _load_secrets_env()
    host = (
        os.environ.get("LOCAL_GPU_HOST")
        or str(secrets.get("LOCAL_GPU_HOST") or "")
        or "127.0.0.1"
    ).strip()

    lm_url = (
        os.environ.get("LM_STUDIO_URL")
        or str(secrets.get("LM_STUDIO_URL") or "")
        or f"http://{host}:{DEFAULT_LM_PORT}"
    ).rstrip("/")

    comfy_url = (
        os.environ.get("COMFYUI_URL")
        or str(secrets.get("COMFYUI_URL") or "")
        or f"http://{host}:{DEFAULT_COMFY_PORT}"
    ).rstrip("/")

    return lm_url, comfy_url


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw) if raw.strip() else {"error": str(e)}
        except json.JSONDecodeError:
            return e.code, {"error": raw or str(e)}
    except Exception as e:
        return 0, {"error": str(e)}


def _http_bytes(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def get_local_vram_info() -> dict[str, Any] | None:
    """Query local nvidia-smi if available on this host."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        proc = subprocess.run(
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
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
        if len(parts) < 5:
            return None
        return {
            "gpu": parts[0],
            "vram_total_mb": int(parts[1]),
            "vram_used_mb": int(parts[2]),
            "vram_free_mb": int(parts[3]),
            "gpu_util_pct": int(parts[4]),
        }
    except Exception:
        return None


def free_comfy_vram(comfy_url: str) -> bool:
    code, _ = _http_json(
        f"{comfy_url}/free",
        method="POST",
        payload={"unload_models": True, "free_memory": True},
        timeout=5.0,
    )
    return 200 <= code < 300


def unload_lm_studio(lm_url: str) -> bool:
    """Best-effort unload of all loaded models in LM Studio via REST API."""
    code, data = _http_json(f"{lm_url}/api/v0/models", timeout=5.0)
    unloaded_any = False
    if 200 <= code < 300 and isinstance(data, dict):
        for m in data.get("data", []):
            if m.get("state") == "loaded" and m.get("id"):
                u_code, _ = _http_json(
                    f"{lm_url}/api/v1/models/unload",
                    method="POST",
                    payload={"instance_id": m["id"]},
                    timeout=15.0,
                )
                if 200 <= u_code < 300:
                    unloaded_any = True
    return unloaded_any


def ensure_lm_model_loaded(lm_url: str, model_id: str, context_length: int = 16384) -> bool:
    """Ensure target model is loaded with Flash Attention & GPU KV cache, unloading other models first."""
    code, data = _http_json(f"{lm_url}/api/v0/models", timeout=5.0)
    loaded_ids: list[str] = []
    if 200 <= code < 300 and isinstance(data, dict):
        for m in data.get("data", []):
            if m.get("state") == "loaded" and m.get("id"):
                loaded_ids.append(m["id"])

    if model_id in loaded_ids:
        return True

    # Unload any other loaded model first to protect 8GB VRAM budget
    for other in loaded_ids:
        _http_json(
            f"{lm_url}/api/v1/models/unload",
            method="POST",
            payload={"instance_id": other},
            timeout=15.0,
        )

    l_code, _ = _http_json(
        f"{lm_url}/api/v1/models/load",
        method="POST",
        payload={
            "model": model_id,
            "context_length": context_length,
            "flash_attention": True,
            "offload_kv_cache_to_gpu": True,
        },
        timeout=120.0,
    )
    return 200 <= l_code < 300


def resolve_model_id(lm_url: str, requested: str) -> str:
    """Resolve friendly alias ('general', 'smart', 'uncensored') to a matching LM Studio model ID."""
    secrets = _load_secrets_env()
    alias_key = requested.lower().strip()
    env_override = os.environ.get(f"LOCAL_GPU_MODEL_{alias_key.upper()}") or secrets.get(
        f"LOCAL_GPU_MODEL_{alias_key.upper()}"
    )
    target = str(env_override).strip() if env_override else MODEL_ALIAS_DEFAULTS.get(alias_key, requested)

    code, data = _http_json(f"{lm_url}/v1/models", timeout=5.0)
    if not (200 <= code < 300) or not isinstance(data, dict):
        return target

    model_ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
    if target in model_ids:
        return target

    # Fuzzy substring match against installed models (case-insensitive)
    needle = target.lower()
    for mid in model_ids:
        if needle in mid.lower():
            return mid
    return target


def cmd_status(args: argparse.Namespace) -> int:
    lm_url, comfy_url = resolve_endpoints()
    lm_code, lm_data = _http_json(f"{lm_url}/v1/models", timeout=4.0)
    comfy_code, comfy_data = _http_json(f"{comfy_url}/system_stats", timeout=4.0)

    lm_models = []
    if 200 <= lm_code < 300 and isinstance(lm_data, dict):
        lm_models = [m.get("id") for m in lm_data.get("data", []) if m.get("id")]

    comfy_vram = None
    if 200 <= comfy_code < 300 and isinstance(comfy_data, dict):
        devices = comfy_data.get("devices") or []
        if devices:
            dev = devices[0]
            comfy_vram = {
                "name": dev.get("name"),
                "vram_total_mb": round(dev.get("vram_total", 0) / (1024 * 1024)),
                "vram_free_mb": round(dev.get("vram_free", 0) / (1024 * 1024)),
            }

    result = {
        "lm_studio": {
            "url": lm_url,
            "online": 200 <= lm_code < 300,
            "models": lm_models,
        },
        "comfyui": {
            "url": comfy_url,
            "online": 200 <= comfy_code < 300,
            "gpu": comfy_vram,
        },
        "local_nvidia_smi": get_local_vram_info(),
    }
    print(json.dumps(result, indent=2))
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    lm_url, _ = resolve_endpoints()
    code, data = _http_json(f"{lm_url}/api/v0/models", timeout=5.0)
    if not (200 <= code < 300):
        code, data = _http_json(f"{lm_url}/v1/models", timeout=5.0)
    if not (200 <= code < 300):
        print(f"ERROR: LM Studio unreachable at {lm_url}: {data}", file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2))
    return 0


def cmd_unload(args: argparse.Namespace) -> int:
    lm_url, comfy_url = resolve_endpoints()
    lm_ok = unload_lm_studio(lm_url)
    comfy_ok = free_comfy_vram(comfy_url)
    print(json.dumps({"lm_studio_unloaded": lm_ok, "comfyui_freed": comfy_ok}, indent=2))
    return 0


def cmd_text(args: argparse.Namespace) -> int:
    lm_url, comfy_url = resolve_endpoints()

    images = getattr(args, "image", None) or []
    try:
        user_content = build_user_content(args.prompt, images)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # Clear ComfyUI VRAM before loading LLM so 8GB cards don't collide
    if not args.skip_handoff:
        free_comfy_vram(comfy_url)

    model_id = resolve_model_id(lm_url, args.model)
    ensure_lm_model_loaded(lm_url, model_id, context_length=args.context_length)
    messages: list[dict[str, Any]] = []
    if args.system:
        messages.append({"role": "system", "content": args.system})
    messages.append({"role": "user", "content": user_content})

    payload: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "temperature": args.temperature,
        "stream": False,
    }
    if args.max_tokens:
        payload["max_tokens"] = args.max_tokens

    code, data = _http_json(
        f"{lm_url}/v1/chat/completions",
        method="POST",
        payload=payload,
        timeout=args.timeout,
    )
    if not (200 <= code < 300):
        print(f"ERROR ({code}) calling {lm_url} with model '{model_id}': {data}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    try:
        msg = data["choices"][0]["message"]
        content = (msg.get("content") or "").strip()
        if not content and msg.get("reasoning_content"):
            content = str(msg["reasoning_content"]).strip()
    except (KeyError, IndexError, TypeError):
        print(json.dumps(data, indent=2))
        return 0
    print(content)
    return 0


def _build_z_image_turbo_workflow(
    prompt: str,
    negative: str,
    unet_name: str,
    clip_name: str,
    vae_name: str,
    width: int,
    height: int,
    steps: int,
    cfg: float,
    seed: int,
) -> dict[str, Any]:
    return {
        "9": {
            "class_type": "UnetLoaderGGUF",
            "inputs": {"unet_name": unet_name},
        },
        "7": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": clip_name, "type": "lumina2", "device": "default"},
        },
        "11": {
            "class_type": "ModelSamplingAuraFlow",
            "inputs": {"model": ["9", 0], "shift": 3.0},
        },
        "8": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["7", 0]},
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["7", 0]},
        },
        "5": {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "10": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": steps,
                "cfg": cfg,
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": 1.0,
                "model": ["11", 0],
                "positive": ["8", 0],
                "negative": ["3", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": vae_name},
        },
        "6": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["10", 0], "vae": ["4", 0]},
        },
        "18": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "zero_local", "images": ["6", 0]},
        },
    }


def _build_sdxl_workflow(
    prompt: str,
    negative: str,
    checkpoint: str,
    width: int,
    height: int,
    steps: int,
    cfg: float,
    seed: int,
) -> dict[str, Any]:
    return {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": steps,
                "cfg": cfg,
                "sampler_name": "dpmpp_2m_sde",
                "scheduler": "karras",
                "denoise": 1.0,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {"ckpt_name": checkpoint},
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative, "clip": ["4", 1]},
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": "zero_local", "images": ["8", 0]},
        },
    }


def _patch_workflow_prompts(
    workflow: dict[str, Any],
    prompt: str,
    negative: str | None,
    seed: int,
    width: int | None,
    height: int | None,
) -> dict[str, Any]:
    """Replace placeholders or standard CLIP/KSampler/EmptyLatent inputs in a ComfyUI API workflow JSON."""
    raw = json.dumps(workflow)
    raw = raw.replace("{{PROMPT}}", prompt.replace('"', '\\"'))
    if negative is not None:
        raw = raw.replace("{{NEGATIVE}}", negative.replace('"', '\\"'))
    patched = json.loads(raw)

    for node in patched.values():
        if not isinstance(node, dict):
            continue
        ctype = node.get("class_type", "")
        inputs = node.get("inputs", {})
        if not isinstance(inputs, dict):
            continue
        if ctype in ("KSampler", "KSamplerAdvanced") and "seed" in inputs:
            inputs["seed"] = seed
        if ctype in ("EmptyLatentImage", "EmptySD3LatentImage"):
            if width:
                inputs["width"] = width
            if height:
                inputs["height"] = height
    return patched


def cmd_image(args: argparse.Namespace) -> int:
    lm_url, comfy_url = resolve_endpoints()

    if not args.skip_handoff:
        unload_lm_studio(lm_url)
        time.sleep(0.5)

    seed = args.seed if args.seed is not None else random.randint(1, 2**31 - 1)

    if args.workflow:
        wf_path = Path(args.workflow)
        if not wf_path.exists():
            print(f"ERROR: Workflow file not found: {wf_path}", file=sys.stderr)
            return 1
        workflow = _patch_workflow_prompts(
            json.loads(wf_path.read_text(encoding="utf-8")),
            prompt=args.prompt,
            negative=args.negative,
            seed=seed,
            width=args.width,
            height=args.height,
        )
    elif args.checkpoint:
        workflow = _build_sdxl_workflow(
            prompt=args.prompt,
            negative=args.negative or "blurry, low quality, watermark, deformed",
            checkpoint=args.checkpoint,
            width=args.width or 1024,
            height=args.height or 1024,
            steps=args.steps or 20,
            cfg=args.cfg if args.cfg is not None else 6.5,
            seed=seed,
        )
    else:
        workflow = _build_z_image_turbo_workflow(
            prompt=args.prompt,
            negative=args.negative or "blurry, ugly, low quality, watermark",
            unet_name=args.unet,
            clip_name=args.clip,
            vae_name=args.vae,
            width=args.width or 1024,
            height=args.height or 1024,
            steps=args.steps or 9,
            cfg=args.cfg if args.cfg is not None else 1.0,
            seed=seed,
        )

    code, resp = _http_json(
        f"{comfy_url}/prompt",
        method="POST",
        payload={"prompt": workflow},
        timeout=15.0,
    )
    if not (200 <= code < 300) or not isinstance(resp, dict) or "prompt_id" not in resp:
        print(f"ERROR ({code}) queueing ComfyUI prompt: {resp}", file=sys.stderr)
        return 1

    prompt_id = resp["prompt_id"]
    deadline = time.time() + args.timeout
    output_image_info: dict[str, Any] | None = None

    while time.time() < deadline:
        h_code, hist = _http_json(f"{comfy_url}/history/{prompt_id}", timeout=10.0)
        if 200 <= h_code < 300 and isinstance(hist, dict) and prompt_id in hist:
            entry = hist[prompt_id]
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                print(f"ERROR: ComfyUI execution failed: {json.dumps(status)}", file=sys.stderr)
                return 1
            for node_out in (entry.get("outputs") or {}).values():
                images = node_out.get("images") or []
                if images:
                    output_image_info = images[0]
                    break
            if output_image_info:
                break
        time.sleep(1.0)

    if not output_image_info:
        print(f"ERROR: Timed out waiting for ComfyUI job {prompt_id}", file=sys.stderr)
        return 1

    qs = urllib.parse.urlencode(
        {
            "filename": output_image_info["filename"],
            "subfolder": output_image_info.get("subfolder", ""),
            "type": output_image_info.get("type", "output"),
        }
    )
    img_bytes = _http_bytes(f"{comfy_url}/view?{qs}", timeout=30.0)

    out_path = Path(args.out) if args.out else Path(f"local_gpu_{seed}.png")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(img_bytes)

    if not args.keep_loaded:
        free_comfy_vram(comfy_url)

    delivered = False
    if args.channel:
        deliver_script = Path(__file__).resolve().parent / "deliver_image.py"
        if deliver_script.exists():
            cmd = [sys.executable, str(deliver_script), str(out_path.resolve()), "--channel", str(args.channel)]
            if args.caption:
                cmd.extend(["--caption", args.caption])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
            delivered = proc.returncode == 0
            if not delivered:
                print(f"WARN: deliver_image.py failed: {proc.stderr.strip()}", file=sys.stderr)

    print(
        json.dumps(
            {
                "path": str(out_path.resolve()),
                "seed": seed,
                "bytes": len(img_bytes),
                "delivered": delivered,
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Invoke local desktop GPU (LM Studio + ComfyUI)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Check LM Studio, ComfyUI, and VRAM status")
    sub.add_parser("models", help="List available LM Studio models")
    sub.add_parser("unload", help="Unload active models from LM Studio and ComfyUI")

    pt = sub.add_parser("text", help="Run a text or vision completion on LM Studio")
    pt.add_argument("prompt", help="User prompt")
    pt.add_argument(
        "--model",
        default="general",
        help="Alias ('general', 'vision', 'smart', 'uncensored') or exact LM Studio model ID",
    )
    pt.add_argument(
        "--image",
        action="append",
        default=[],
        help="Image file path or URL to attach for vision models (repeatable)",
    )
    pt.add_argument("--system", default="", help="Optional system prompt")
    pt.add_argument("--temperature", type=float, default=0.7)
    pt.add_argument("--context-length", type=int, default=16384)
    pt.add_argument("--max-tokens", type=int, default=0)
    pt.add_argument("--timeout", type=float, default=180.0)
    pt.add_argument("--skip-handoff", action="store_true", help="Do not call ComfyUI /free first")
    pt.add_argument("--json", action="store_true", help="Print full OpenAI JSON response")

    pi = sub.add_parser("image", help="Generate an image via ComfyUI")
    pi.add_argument("prompt", help="Positive image prompt")
    pi.add_argument("--negative", default="", help="Negative prompt")
    pi.add_argument("--workflow", default="", help="Path to ComfyUI API workflow JSON")
    pi.add_argument("--checkpoint", default="", help="SDXL checkpoint filename (uses SDXL instead of Z-Image-Turbo)")
    pi.add_argument("--unet", default="z-image-turbo-Q4_K_M.gguf", help="GGUF diffusion model filename")
    pi.add_argument("--clip", default="qwen_3_4b_fp8_mixed.safetensors", help="Text encoder filename")
    pi.add_argument("--vae", default="ae.safetensors", help="VAE filename")
    pi.add_argument("--width", type=int, default=1024)
    pi.add_argument("--height", type=int, default=1024)
    pi.add_argument("--steps", type=int, default=0, help="Sampling steps (default: 9 for Z-Image-Turbo, 20 for SDXL)")
    pi.add_argument("--cfg", type=float, default=None, help="CFG scale (default: 1.0 for Z-Image-Turbo, 6.5 for SDXL)")
    pi.add_argument("--seed", type=int, default=None)
    pi.add_argument("--out", default="", help="Output PNG path")
    pi.add_argument("--channel", default="", help="Optional Discord channel ID to upload via deliver_image.py")
    pi.add_argument("--caption", default="", help="Optional Discord caption when --channel is set")
    pi.add_argument("--timeout", type=float, default=240.0)
    pi.add_argument("--skip-handoff", action="store_true", help="Do not unload LM Studio first")
    pi.add_argument("--keep-loaded", action="store_true", help="Skip ComfyUI /free after generation")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    handlers = {
        "status": cmd_status,
        "models": cmd_models,
        "unload": cmd_unload,
        "text": cmd_text,
        "image": cmd_image,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
