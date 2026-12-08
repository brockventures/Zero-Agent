#!/usr/bin/env python3
# ruff: noqa: BLE001, EXE001, PLW1510, S110
"""Live model registry, alias resolution, and fallback selection for the Discord bridge.

The `agy` CLI validates `--model` against a model list it fetches at runtime, and that list
changes over time (models are added and retired). This module keeps the bridge honest:

1. `list_available_models()` asks the CLI (`agy models`) what actually exists, with a short
   on-disk cache and a stale-cache fallback when the fetch fails.
2. `resolve_model()` maps user shortcuts (`sonnet`, `3.8-low`, `opus`, ...) onto real model IDs.
3. `preflight_model()` validates the configured model before a spawn and, if it is missing,
   swaps in the fallback (default: Claude Sonnet, medium effort) and returns a user-facing notice.
4. `is_model_error()` recognizes the CLI's model-rejection text so callers can retry reactively.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

DEFAULT_FALLBACK_MODEL = "claude-sonnet-5-5-medium"
CACHE_TTL_SECONDS = 600
FORCED_REFRESH_MIN_AGE_SECONDS = 60

DEFAULT_MODEL_TIER_FAST = "gemini-4-hydrogen-medium"
DEFAULT_MODEL_TIER_MEDIUM = "gemini-4-neon-medium"
DEFAULT_MODEL_TIER_HIGH = "gemini-4-neon-high"
DEFAULT_MODEL_TIER_IMAGE = "gemini-4-hydrogen-medium"

MODEL_TIER_FAST: str = os.environ.get("ZERO_MODEL_TIER_FAST", "").strip() or DEFAULT_MODEL_TIER_FAST
MODEL_TIER_MEDIUM: str = os.environ.get("ZERO_MODEL_TIER_MEDIUM", "").strip() or DEFAULT_MODEL_TIER_MEDIUM
MODEL_TIER_HIGH: str = os.environ.get("ZERO_MODEL_TIER_HIGH", "").strip() or DEFAULT_MODEL_TIER_HIGH
MODEL_TIER_IMAGE: str = os.environ.get("ZERO_MODEL_TIER_IMAGE", "").strip() or DEFAULT_MODEL_TIER_IMAGE

_TIER_ENV_MAP: dict[str, str] = {
    "fast": "ZERO_MODEL_TIER_FAST",
    "medium": "ZERO_MODEL_TIER_MEDIUM",
    "high": "ZERO_MODEL_TIER_HIGH",
    "image": "ZERO_MODEL_TIER_IMAGE",
}


def get_tier_model(tier: str, default: str | None = None) -> str:
    """Resolve the canonical model ID for a global tier ('fast', 'medium', 'high', 'image').

    Checks runtime ZERO_MODEL_TIER_<TIER> environment overrides first, then falls back
    to the module-level MODEL_TIER_<TIER> constant (or FAST when `tier` is unknown
    and no explicit `default` is provided).
    """
    key = str(tier or "").strip().lower()
    if key.startswith("model_tier_"):
        key = key[len("model_tier_"):]
    elif key.startswith("tier_"):
        key = key[len("tier_"):]
    if key == "med":
        key = "medium"

    if key in _TIER_ENV_MAP:
        env_val = os.environ.get(_TIER_ENV_MAP[key], "").strip()
        if env_val:
            return env_val
        return {
            "fast": MODEL_TIER_FAST,
            "medium": MODEL_TIER_MEDIUM,
            "high": MODEL_TIER_HIGH,
            "image": MODEL_TIER_IMAGE,
        }[key]

    if default is not None:
        return default
    return os.environ.get("ZERO_MODEL_TIER_FAST", "").strip() or MODEL_TIER_FAST

MODEL_ERROR_RE = re.compile(r"invalid model selection|not recognized as a known model", re.IGNORECASE)

_EFFORT_ALIASES = {
    "low": "low",
    "lite": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}
_EFFORT_PREFERENCE = ("high", "medium", "low", "xhigh")


def _data_dir() -> Path:
    from tools.bridge_state import DATA_DIR
    return Path(DATA_DIR)


def _cache_file() -> Path:
    return _data_dir() / "available_models.json"


def _config_file() -> Path:
    return _data_dir() / "runtime_config.json"


def is_model_error(text: str | None) -> bool:
    """True if CLI output is the 'model not recognized' rejection."""
    return bool(text and MODEL_ERROR_RE.search(text))


def parse_models_output(stdout: str) -> dict[str, str]:
    """Parse `agy models` output (`<id>\\t<label>` per line) into {id: label}."""
    models: dict[str, str] = {}
    for line in (stdout or "").splitlines():
        parts = line.rstrip().split("\t", 1)
        mid = parts[0].strip()
        if not mid or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", mid):
            continue
        models[mid] = parts[1].strip() if len(parts) > 1 and parts[1].strip() else mid
    return models


def _read_cache() -> dict | None:
    try:
        with open(_cache_file()) as f:
            data = json.load(f)
        if isinstance(data.get("models"), dict) and data["models"]:
            return data
    except Exception:
        pass
    return None


def _fetch_models(timeout: int = 45) -> dict[str, str]:
    """Query the CLI for its current model list. Returns {} on any failure."""
    try:
        res = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0:
            return parse_models_output(res.stdout)
    except Exception:
        pass
    return {}


def _write_cache(models: dict[str, str]) -> None:
    try:
        tmp = _cache_file().with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump({"fetched_at": time.time(), "models": models}, f, indent=2)
        tmp.replace(_cache_file())
    except Exception:
        pass


def list_available_models(
    force: bool = False,
    max_age: float = CACHE_TTL_SECONDS,
    timeout: int = 45,
    cache_only: bool = False,
) -> dict[str, str]:
    """Return {model_id: label} for models the CLI currently accepts.

    Uses a fresh cache when possible (`force` still honors a short anti-hammering window).
    If `cache_only` is True, immediately returns whatever is cached on disk (or {}) without
    spawning a blocking `agy models` subprocess (essential for <3s Discord autocomplete).
    If the live fetch fails, returns the stale cache (or {} when nothing has ever been fetched).
    """
    cache = _read_cache()
    if cache_only:
        return cache["models"] if cache else {}
    age = (time.time() - cache.get("fetched_at", 0)) if cache else None
    if cache and not force and age < max_age:
        return cache["models"]
    if cache and force and age < FORCED_REFRESH_MIN_AGE_SECONDS:
        return cache["models"]

    models = _fetch_models(timeout)
    if models:
        _write_cache(models)
        return models
    return cache["models"] if cache else {}


def _norm_id(model_id: str) -> str:
    # claude-sonnet-5-5-medium -> claude-sonnet-5.5-medium (so "5.5" matches as one token)
    return re.sub(r"(?<=\d)-(?=\d)", ".", model_id.lower())


def _parse_id(model_id: str) -> tuple[list[str], str | None, tuple[int, ...]]:
    toks = _norm_id(model_id).split("-")
    effort = toks[-1] if toks[-1] in ("low", "medium", "high", "xhigh") else None
    base = toks[:-1] if effort else toks
    ver_tok = next((t for t in base if re.fullmatch(r"\d+(\.\d+)*", t)), "0")
    return base, effort, tuple(int(x) for x in ver_tok.split("."))


def resolve_model(requested: str | None, available: dict[str, str]) -> str | None:
    """Map a model ID or shortcut onto a real model ID, or None if nothing matches.

    Shortcuts are matched against the live list: `sonnet`, `claude` (= sonnet), `opus`, `gpt`,
    `neon`, `hydrogen`, `flash`, `3.8`, `3.8-low`, `flash-med`, `sonnet-medium`. Without an effort
    suffix the highest available effort is used; with one, only that effort matches.
    """
    if not requested or not available:
        return None
    req = requested.strip()
    if req in available:
        return req

    req_n = _norm_id(req)
    # Explicit fast-path shortcuts
    if req_n == "flash" and "gemini-4-hydrogen-high" in available:
        return "gemini-4-hydrogen-high"
    if req_n in ("neon", "neon-high") and "gemini-4-neon-high" in available:
        return "gemini-4-neon-high"
    if req_n in ("neon-med", "neon-medium") and "gemini-4-neon-medium" in available:
        return "gemini-4-neon-medium"
    if req_n == "neon-low" and "gemini-4-neon-low" in available:
        return "gemini-4-neon-low"
    if req_n == "neon-xhigh" and "gemini-4-neon-xhigh" in available:
        return "gemini-4-neon-xhigh"
    if req_n in ("hydrogen", "hydrogen-high") and "gemini-4-hydrogen-high" in available:
        return "gemini-4-hydrogen-high"
    if req_n in ("hydrogen-med", "hydrogen-medium") and "gemini-4-hydrogen-medium" in available:
        return "gemini-4-hydrogen-medium"
    if req_n == "hydrogen-xhigh" and "gemini-4-hydrogen-xhigh" in available:
        return "gemini-4-hydrogen-xhigh"
    if req_n in ("argon", "4", "gemini-4") and "gemini-4-argon-high" in available:
        return "gemini-4-argon-high"
    if req_n in ("carbon", "carbon-high") and "gemini-4-carbon-high" in available:
        return "gemini-4-carbon-high"
    if req_n in ("carbon-med", "carbon-medium") and "gemini-4-carbon-medium" in available:
        return "gemini-4-carbon-medium"
    if req_n == "carbon-low" and "gemini-4-carbon-low" in available:
        return "gemini-4-carbon-low"

    m = re.search(r"-(low|lite|med|medium|high|xhigh)$", req_n)
    effort = _EFFORT_ALIASES[m.group(1)] if m else None
    base_s = req_n[: m.start()] if m else req_n
    want = [t for t in re.split(r"[-\s]+", base_s) if t]
    if want == ["claude"]:
        want = ["sonnet"]
    if not want:
        return None

    cands = []
    for mid in available:
        base, eff, ver = _parse_id(mid)
        if all(w in base for w in want):
            cands.append((mid, eff, ver))
    if effort:
        cands = [c for c in cands if c[1] == effort]
    if not cands:
        return None

    def rank(c):
        pref = _EFFORT_PREFERENCE.index(c[1]) if c[1] in _EFFORT_PREFERENCE else len(_EFFORT_PREFERENCE)
        return (c[2], -pref)

    return max(cands, key=rank)[0]


def configured_fallback() -> str:
    """Fallback model from runtime_config.json (`fallback_model`), else the Sonnet-medium default."""
    try:
        with open(_config_file()) as f:
            return json.load(f).get("fallback_model") or DEFAULT_FALLBACK_MODEL
    except Exception:
        return DEFAULT_FALLBACK_MODEL


def get_fallback_model(available: dict[str, str], exclude: str | None = None) -> str | None:
    """Pick the fallback: configured model if real, else best Sonnet-medium, else any medium, else any."""
    pref = configured_fallback()
    if pref in available and pref != exclude:
        return pref
    sonnet = resolve_model("sonnet-medium", available)
    if sonnet and sonnet != exclude:
        return sonnet
    others = [m for m in available if m != exclude]
    for mid in others:
        if _parse_id(mid)[1] == "medium":
            return mid
    return others[0] if others else None


def format_fallback_notice(requested: str, fallback: str, reason: str = "is not available in the CLI model list") -> str:
    return (
        f"⚠️ **Model fallback:** `{requested}` {reason}. "
        f"Running on `{fallback}` instead. Pick a valid model with `!model`."
    )


def preflight_model(requested: str) -> tuple[str, str | None]:
    """Validate `requested` against the live model list before spawning the CLI.

    Returns (model_to_use, notice). `notice` is non-None exactly when a fallback was substituted.
    If the model list cannot be fetched at all, fail open and return the requested model.
    Because the CLI's list can vary between calls, a missing model triggers one fresh live
    re-fetch (bypassing the cache) before the fallback is used.
    """
    available = list_available_models()
    if not available or requested in available:
        return requested, None
    fresh = _fetch_models()
    if fresh:
        _write_cache(fresh)
        available = fresh
    if requested in available:
        return requested, None
    fallback = get_fallback_model(available, exclude=requested)
    if not fallback:
        return requested, None
    return fallback, format_fallback_notice(requested, fallback)


class ModelSelectionError(RuntimeError):
    """Raised when the CLI rejects the configured model at spawn time."""

    def __init__(self, model: str, detail: str = ""):
        super().__init__(f"CLI rejected model '{model}': {detail}".strip())
        self.model = model
        self.detail = detail


def set_fallback_model(model_id: str) -> None:
    """Persist the fallback model into runtime_config.json without touching other keys."""
    cfg: dict = {}
    try:
        with open(_config_file()) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            cfg = loaded
    except Exception:
        cfg = {}
    cfg["fallback_model"] = model_id
    with open(_config_file(), "w") as f:
        json.dump(cfg, f, indent=2)

CHANNEL_MODEL_OVERRIDES: dict[int, str] = {
    # Tier 1: High — Heavy Engineering, Hardware/CAD & Escalations
    1555973316752449576: MODEL_TIER_HIGH,  # #3d-print
    1544953279664889888: MODEL_TIER_HIGH,  # #zero-ops / #harness-management
    1548196930788524094: MODEL_TIER_HIGH,  # #projects
    1551465050072416286: MODEL_TIER_HIGH,  # #side-project
    1561509863018856468: MODEL_TIER_HIGH,  # #gotchi
    1552732003076669460: MODEL_TIER_HIGH,  # #mirrormere
    1562899941595160657: MODEL_TIER_HIGH,  # #forge
    # Tier 2: Medium — Domain & Household Ops
    1534452820995080192: MODEL_TIER_MEDIUM,  # #lounge
    1548196929308065893: MODEL_TIER_MEDIUM,  # #baseball
    1544955532765560924: MODEL_TIER_MEDIUM,  # #finances
    1550577910757458015: MODEL_TIER_MEDIUM,  # #vault
    1544953275877556334: MODEL_TIER_MEDIUM,  # #home-assistant
    1544955535722545253: MODEL_TIER_MEDIUM,  # #homelab
    1558202642663211169: MODEL_TIER_MEDIUM,  # #agora
    1562246590943461429: MODEL_TIER_MEDIUM,  # #gotchi-chat / #gotchi-log
    1550577908811178095: MODEL_TIER_MEDIUM,  # #brock-house
    1544955538033348618: MODEL_TIER_MEDIUM,  # #shopping
    1544953277592899615: MODEL_TIER_MEDIUM,  # #steam-deck
    # Tier 3: Fast — Live Chat, Social & Notification Channels
    1542081375287640084: MODEL_TIER_FAST,  # #zero-chat
    1534436119888793750: MODEL_TIER_FAST,  # #the-banana-stand
    1562544598423965856: MODEL_TIER_FAST,  # #r-residentagents
    1330447543477338202: MODEL_TIER_FAST,  # #server-updates
    1210466877835313155: MODEL_TIER_FAST,  # #seerr-notifications
    1453427860793463000: MODEL_TIER_FAST,  # #seerr-requests-and-chat
}

SYNTHESIS_TURN_MODEL = MODEL_TIER_FAST


def get_channel_model_override(
    channel_id: int | str | None = None,
    channel_name: str | None = None,
) -> str | None:
    """Return a pinned model ID for specific channels across the 3-tier Neon + Hydrogen architecture, or None."""
    if channel_id is not None and str(channel_id).isdigit():
        cid = int(channel_id)
        if cid in CHANNEL_MODEL_OVERRIDES:
            return CHANNEL_MODEL_OVERRIDES[cid]
    if channel_name:
        cname = str(channel_name).strip().lstrip("#").lower()
        if cname in (
            "3d-print",
            "zero-ops",
            "harness-management",
            "projects",
            "side-project",
            "gotchi",
            "mirrormere",
            "forge",
        ):
            return get_tier_model("high")
        if cname in (
            "lounge",
            "baseball",
            "finances",
            "vault",
            "home-assistant",
            "homelab",
            "agora",
            "gotchi-chat",
            "gotchi-log",
            "brock-house",
            "shopping",
            "steam-deck",
        ):
            return get_tier_model("medium")
        if cname in (
            "zero-chat",
            "the-banana-stand",
            "r-residentagents",
        ) or cname == "server-updates" or cname.startswith("seer"):
            return get_tier_model("fast")
    return None


def normalize_channel_id(channel_id: Any) -> int | str | None:
    """Return a valid int or digit-string channel ID, or None for booleans/mocks/invalid values."""
    if isinstance(channel_id, int) and not isinstance(channel_id, bool):
        return channel_id
    if isinstance(channel_id, str) and channel_id.strip().isdigit():
        return channel_id.strip()
    return None


def resolve_effective_channel_model(
    channel_id: Any = None,
    channel_name: Any = None,
    global_model: str | None = None,
) -> tuple[str | None, str, str | None]:
    """Resolve (effective_model, source, default_tier_pin) for a channel.

    Precedence:
      1. Live per-channel runtime override (get_channel_runtime_model) -> source="channel_override"
      2. Hardcoded default channel tier pin (get_channel_model_override) -> source="tier_pin"
      3. Global active model fallback -> source="global"
    """
    from tools.bridge_state import get_active_model, get_channel_runtime_model

    valid_cid = normalize_channel_id(channel_id)
    safe_name = channel_name if isinstance(channel_name, str) else None
    runtime_override = get_channel_runtime_model(valid_cid) if valid_cid is not None else None
    tier_pin = get_channel_model_override(valid_cid, safe_name)
    fallback_global = global_model if global_model is not None else get_active_model()

    if runtime_override:
        return runtime_override, "channel_override", tier_pin
    if tier_pin:
        return tier_pin, "tier_pin", tier_pin
    return fallback_global, "global", None


def format_channel_model_status_line(
    effective_model: str | None,
    source: str,
    tier_pin: str | None,
    global_model: str | None,
) -> str:
    """Format the status header line for /model queries."""
    if source == "channel_override":
        default_label = tier_pin or global_model or "none"
        return f"🤖 **Current Active Model:** `{effective_model}` (live channel override; default: `{default_label}`)"
    if source == "tier_pin":
        return f"🤖 **Current Active Model:** `{effective_model}` (default channel tier pin; global: `{global_model}`)"
    return f"🤖 **Current Active Model:** `{effective_model}`"
