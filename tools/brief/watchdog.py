"""Pure-Python heartbeat and failed-event watchdog for BRIEF (zero LLM calls)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.brief.config import (
    DEFAULT_CHANNEL_ID,
    DEFAULT_SECRETS_PATH,
    DEFAULT_STATE_DIR,
    VALID_RUNTIME_MODES,
    BriefConfig,
    is_kill_switch_active,
)
from tools.brief.queue import BriefQueue

try:
    from tools.bridge_formatting import strip_markdown_for_push_preview
except ImportError:  # pragma: no cover - safe fallback if bridge_formatting unavailable

    def strip_markdown_for_push_preview(text: str, *_args: Any, **_kwargs: Any) -> str:
        return text

logger = logging.getLogger(__name__)

_DISCORD_API_BASE = "https://discord.com/api/v10"
_DISCORD_USER_AGENT = "DiscordBot (https://github.com/brockventures/Zero-Agent, 1.0)"
_MAX_ALERT_CHARS = 1900
_MD_LINK_OR_URL_RE = re.compile(
    r"(\[[^\]]+\]\()(<)?(https?://(?:[^\s<>()]|\([^\s<>()]*\))+)(>)?(\))"
    r"|(?<!<)(https?://[^\s<>]+)"
)

_KNOWN_COMPONENTS = ("gmail_watcher", "calendar_watcher", "router")
_WEBHOOK_CACHE_LOCK = threading.Lock()
_WEBHOOK_URL_CACHE: dict[tuple[int, str], str] = {}

__all__ = [
    "BriefTypingHeartbeat",
    "check_brief_health",
    "clear_webhook_cache",
    "dispatch_brief_discord_message",
    "generate_brief_avatar_png",
    "main",
    "post_brief_alert",
    "resolve_or_create_brief_webhook",
    "run_watchdog",
    "send_brief_typing_indicator",
    "set_brief_webhook_avatar",
]


def _format_pt_timestamp(ts: float | None, tz_name: str = "America/Los_Angeles") -> str:
    epoch = time.time() if ts is None else float(ts)
    tz = ZoneInfo(tz_name)
    dt = datetime.fromtimestamp(epoch, tz=UTC).astimezone(tz)
    label = "PT" if tz_name == "America/Los_Angeles" else (dt.tzname() or "PT")
    return f"{dt.strftime('%Y-%m-%d %H:%M')} {label}"


def _wrap_urls_in_angles(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return f"{match.group(1)}<{match.group(3)}>{match.group(5)}"
        url = match.group(6)
        trailing = ""
        while url and url[-1] in ".,;:!?":
            trailing = url[-1] + trailing
            url = url[:-1]
        while url.endswith(")") and url.count(")") > url.count("("):
            trailing = ")" + trailing
            url = url[:-1]
        return f"<{url}>{trailing}"

    return _MD_LINK_OR_URL_RE.sub(_replace, text)


def _format_plain_alert(message: str, max_chars: int = _MAX_ALERT_CHARS) -> str:
    wrapped = _wrap_urls_in_angles(str(message or "").strip())
    if len(wrapped) <= max_chars:
        return wrapped
    return wrapped[: max_chars - 3].rstrip() + "..."


def _resolve_discord_bot_token(secrets_path: Path | str | None = DEFAULT_SECRETS_PATH) -> str:
    env_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if env_token:
        return env_token
    if secrets_path is None:
        return ""
    path = Path(secrets_path)
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("DISCORD_BOT_TOKEN") or "").strip()


def _resolve_discord_webhook_url_override(
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
) -> str:
    env_url = os.environ.get("BRIEF_DISCORD_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url
    if secrets_path is None:
        return ""
    path = Path(secrets_path)
    if not path.is_file():
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("BRIEF_DISCORD_WEBHOOK_URL") or "").strip()


def _is_valid_discord_webhook_url(url: str) -> bool:
    candidate = str(url or "").strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    if not candidate.startswith("https://discord.com/api/"):
        return False
    parsed = urllib.parse.urlsplit(candidate)
    return (
        parsed.scheme == "https"
        and parsed.netloc == "discord.com"
        and parsed.path.startswith("/api/")
        and len(parsed.path) > len("/api/")
    )


def clear_webhook_cache() -> None:
    """Clear the in-memory Discord webhook URL cache."""
    with _WEBHOOK_CACHE_LOCK:
        _WEBHOOK_URL_CACHE.clear()


def resolve_or_create_brief_webhook(
    channel_id: int,
    *,
    bot_token: str,
    webhook_name: str = "BRIEF",
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    timeout: float = 15.0,
    force_refresh: bool = False,
) -> str | None:
    """Resolve an existing incoming Discord webhook or create one on the trusted gate side."""
    override = _resolve_discord_webhook_url_override(secrets_path=secrets_path)
    if override:
        if _is_valid_discord_webhook_url(override):
            return override
        logger.warning(
            "Ignoring invalid BRIEF_DISCORD_WEBHOOK_URL override; expected https://discord.com/api/..."
        )

    clean_name = str(webhook_name or "").strip() or "BRIEF"
    cache_key = (int(channel_id), clean_name.lower())
    if not force_refresh:
        with _WEBHOOK_CACHE_LOCK:
            cached = _WEBHOOK_URL_CACHE.get(cache_key)
        if cached:
            return cached

    clean_token = str(bot_token or "").strip()
    if not clean_token:
        logger.warning("DISCORD_BOT_TOKEN not configured; cannot resolve BRIEF webhook.")
        return None

    list_url = f"{_DISCORD_API_BASE}/channels/{int(channel_id)}/webhooks"
    get_req = urllib.request.Request(
        list_url,
        headers={
            "Authorization": f"Bot {clean_token}",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(get_req, timeout=timeout) as resp:
            raw_list = resp.read().decode("utf-8")
        hooks = json.loads(raw_list) if raw_list.strip() else []
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        OSError,
        TimeoutError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        logger.warning("Failed to list Discord webhooks for channel %s: %s", channel_id, exc)
        return None

    if isinstance(hooks, list):
        for hook in hooks:
            if not isinstance(hook, dict):
                continue
            hook_type = hook.get("type", 1)
            if hook_type not in (1, "1", None):
                continue
            hook_name = str(hook.get("name") or "").strip()
            hook_id = str(hook.get("id") or "").strip()
            hook_token = str(hook.get("token") or "").strip()
            if hook_name.lower() == clean_name.lower() and hook_id and hook_token:
                webhook_url = f"{_DISCORD_API_BASE}/webhooks/{hook_id}/{hook_token}"
                with _WEBHOOK_CACHE_LOCK:
                    _WEBHOOK_URL_CACHE[cache_key] = webhook_url
                return webhook_url

    create_req = urllib.request.Request(
        list_url,
        data=json.dumps({"name": clean_name}).encode("utf-8"),
        headers={
            "Authorization": f"Bot {clean_token}",
            "Content-Type": "application/json",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(create_req, timeout=timeout) as resp:
            raw_created = resp.read().decode("utf-8")
        created = json.loads(raw_created) if raw_created.strip() else {}
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        OSError,
        TimeoutError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        logger.warning("Failed to create Discord webhook in channel %s: %s", channel_id, exc)
        return None

    if not isinstance(created, dict):
        logger.warning("Unexpected Discord webhook creation response in channel %s.", channel_id)
        return None

    hook_id = str(created.get("id") or "").strip()
    hook_token = str(created.get("token") or "").strip()
    if not hook_id or not hook_token:
        logger.warning("Created Discord webhook missing id/token in channel %s.", channel_id)
        return None

    webhook_url = f"{_DISCORD_API_BASE}/webhooks/{hook_id}/{hook_token}"
    with _WEBHOOK_CACHE_LOCK:
        _WEBHOOK_URL_CACHE[cache_key] = webhook_url
    return webhook_url


def _append_wait_true(webhook_url: str, *, with_components: bool = False) -> str:
    parts = urllib.parse.urlsplit(webhook_url)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    updated: list[tuple[str, str]] = []
    has_wait = False
    has_components = False
    for key, val in query_pairs:
        if key == "wait":
            if not has_wait:
                updated.append(("wait", "true"))
                has_wait = True
            continue
        if key == "with_components":
            has_components = True
        updated.append((key, val))
    if not has_wait:
        updated.append(("wait", "true"))
    if with_components and not has_components:
        updated.append(("with_components", "true"))
    new_query = urllib.parse.urlencode(updated)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _build_webhook_edit_url(
    webhook_url: str,
    message_id: str,
    *,
    with_components: bool = False,
) -> str:
    parts = urllib.parse.urlsplit(webhook_url)
    base_path = parts.path.rstrip("/")
    edit_path = f"{base_path}/messages/{urllib.parse.quote(str(message_id), safe='')}"
    query_pairs = [
        (key, val)
        for key, val in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key != "wait"
    ]
    if with_components and not any(key == "with_components" for key, _ in query_pairs):
        query_pairs.append(("with_components", "true"))
    new_query = urllib.parse.urlencode(query_pairs)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, edit_path, new_query, ""))


def _extract_message_id(raw_resp: bytes) -> str | None:
    if not raw_resp:
        return None
    try:
        decoded = raw_resp.decode("utf-8")
        payload = json.loads(decoded) if decoded.strip() else None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    msg_id = str(payload.get("id") or "").strip()
    return msg_id or None


def _prepare_push_preview_content(
    content: str,
    *,
    strip_push_preview: bool = True,
) -> tuple[str, bool]:
    """Return (initial_content, needs_markdown_restore) for clean mobile push notifications."""
    if not strip_push_preview or not content:
        return content, False
    initial_content = strip_markdown_for_push_preview(content)
    if initial_content and initial_content.strip() and initial_content != content:
        return initial_content, True
    return content, False


def _extract_embed_push_preview(
    embeds: Sequence[Mapping[str, Any]] | None,
    max_chars: int = 140,
) -> str:
    """Build a concise plain-text push notification preview from the first embed."""
    if not embeds or max_chars <= 0:
        return ""
    first = embeds[0]
    if not isinstance(first, Mapping):
        return ""
    raw_title = str(first.get("title") or "").strip()
    title = " ".join(strip_markdown_for_push_preview(raw_title).split()) if raw_title else ""

    raw_desc = str(first.get("description") or "").strip()
    desc_line = ""
    if raw_desc:
        stripped_desc = strip_markdown_for_push_preview(raw_desc)
        for line in stripped_desc.splitlines():
            candidate = " ".join(line.split())
            if candidate:
                desc_line = candidate
                break

    if title and desc_line:
        preview = f"{title} \u2014 {desc_line}"
    else:
        preview = title or desc_line

    if not preview:
        return ""
    if len(preview) <= max_chars:
        return preview
    if max_chars <= 3:
        return preview[:max_chars]
    return preview[: max_chars - 3].rstrip() + "..."


def _build_push_preview_patch_payload(
    content: str,
    *,
    embeds: Sequence[Mapping[str, Any]] | None = None,
    components: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the in-place PATCH payload restoring content, embeds, and components."""
    patch_payload: dict[str, Any] = {"content": content}
    if embeds is not None:
        patch_payload["embeds"] = list(embeds)
    if components is not None:
        patch_payload["components"] = list(components)
    return patch_payload


def _patch_discord_markdown_restore(
    patch_url: str,
    patch_payload: Mapping[str, Any],
    *,
    bot_token: str = "",
    timeout: float = 15.0,
    context_label: str = "BRIEF message",
) -> None:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": _DISCORD_USER_AGENT,
    }
    if bot_token:
        headers["Authorization"] = f"Bot {bot_token}"
    req = urllib.request.Request(
        patch_url,
        data=json.dumps(dict(patch_payload)).encode("utf-8"),
        headers=headers,
        method="PATCH",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Failed to restore markdown after push preview (%s): %s", context_label, exc)


def _post_discord_webhook_message(
    webhook_url: str,
    payload: Mapping[str, Any],
    *,
    timeout: float = 15.0,
    strip_push_preview: bool = True,
) -> tuple[bool, int | None]:
    post_payload = dict(payload)
    rich_content = post_payload.get("content")
    needs_restore = False
    needs_embed_restore = False
    if isinstance(rich_content, str) and rich_content:
        initial_content, needs_restore = _prepare_push_preview_content(
            rich_content,
            strip_push_preview=strip_push_preview,
        )
        if needs_restore:
            post_payload["content"] = initial_content
    elif strip_push_preview and not rich_content and post_payload.get("embeds"):
        embed_preview = _extract_embed_push_preview(post_payload.get("embeds"))
        if embed_preview:
            post_payload["content"] = embed_preview
            post_payload["allowed_mentions"] = {"parse": []}
            post_payload.pop("embeds", None)
            post_payload.pop("components", None)
            needs_embed_restore = True

    post_has_components = bool(post_payload.get("components"))
    has_components = bool(payload.get("components"))
    req = urllib.request.Request(
        _append_wait_true(webhook_url, with_components=post_has_components),
        data=json.dumps(post_payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_resp = resp.read()
    except urllib.error.HTTPError as exc:
        logger.warning("Failed to post BRIEF webhook message (%s): %s", exc.code, exc)
        return False, int(exc.code)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Failed to post BRIEF webhook message: %s", exc)
        return False, None

    if needs_embed_restore or (needs_restore and isinstance(rich_content, str)):
        msg_id = _extract_message_id(raw_resp)
        if msg_id:
            restored_content = "" if needs_embed_restore else str(rich_content or "")
            patch_payload = _build_push_preview_patch_payload(
                restored_content,
                embeds=payload.get("embeds"),
                components=payload.get("components"),
            )
            _patch_discord_markdown_restore(
                _build_webhook_edit_url(webhook_url, msg_id, with_components=has_components),
                patch_payload,
                timeout=timeout,
                context_label=f"webhook message {msg_id}",
            )
    return True, None


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    chunk = chunk_type + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)


def _generate_brief_avatar_png_pure(size: int = 256) -> bytes:
    """Pure-Python PNG fallback producing a 256x256 dark-slate badge with gold/white 'B' emblem."""
    slate = (15, 23, 42, 255)
    gold = (212, 160, 23, 255)
    white = (248, 250, 252, 255)
    transparent = (0, 0, 0, 0)

    margin = 12
    radius = 48
    border = 5
    inner_min = margin + border
    inner_max = size - 1 - margin - border

    def _in_rounded_rect(x: int, y: int, x0: int, y0: int, x1: int, y1: int, r: int) -> bool:
        if x < x0 or x > x1 or y < y0 or y > y1:
            return False
        cx = x0 + r if x < x0 + r else min(x, x1 - r)
        cy = y0 + r if y < y0 + r else min(y, y1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            if not _in_rounded_rect(x, y, margin, margin, size - 1 - margin, size - 1 - margin, radius):
                rgba = transparent
            elif (
                not _in_rounded_rect(
                    x, y, inner_min, inner_min, inner_max, inner_max, max(8, radius - border)
                )
                or _in_rounded_rect(x, y, 72, 60, 92, 196, 6)
            ):
                rgba = gold
            elif (
                _in_rounded_rect(x, y, 88, 60, 172, 129, 32)
                and not _in_rounded_rect(x, y, 108, 80, 150, 109, 14)
            ) or (
                _in_rounded_rect(x, y, 88, 123, 180, 196, 36)
                and not _in_rounded_rect(x, y, 108, 143, 158, 176, 16)
            ):
                rgba = white
            else:
                rgba = slate
            rows.extend(rgba)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def generate_brief_avatar_png() -> bytes:
    """Generate a crisp 256x256 minimalist dark-slate BRIEF badge PNG with gold/white emblem."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return _generate_brief_avatar_png_pure(256)

    scale = 2
    canvas_size = 256 * scale
    slate = (15, 23, 42, 255)
    gold = (212, 160, 23, 255)
    white = (248, 250, 252, 255)

    img = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer dark-slate rounded badge with subtle gold perimeter accent.
    draw.rounded_rectangle(
        [24, 24, canvas_size - 24, canvas_size - 24],
        radius=96,
        fill=slate,
        outline=gold,
        width=10,
    )
    # Geometric 'B' emblem: white bowls + crisp gold left spine.
    draw.rounded_rectangle([176, 120, 344, 258], radius=66, fill=white)
    draw.rounded_rectangle([176, 246, 360, 392], radius=72, fill=white)
    draw.rounded_rectangle([208, 160, 300, 218], radius=26, fill=slate)
    draw.rounded_rectangle([208, 286, 316, 352], radius=32, fill=slate)
    draw.rounded_rectangle([144, 120, 188, 392], radius=12, fill=gold)

    final_img = img.resize((256, 256), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_img.save(buf, format="PNG")
    return buf.getvalue()


def _extract_webhook_id_from_url(webhook_url: str) -> str | None:
    parsed = urllib.parse.urlsplit(str(webhook_url or "").strip())
    parts = [part for part in parsed.path.split("/") if part]
    if "webhooks" not in parts:
        return None
    idx = parts.index("webhooks")
    if idx + 1 >= len(parts):
        return None
    webhook_id = parts[idx + 1].strip()
    return webhook_id or None


def set_brief_webhook_avatar(
    channel_id: int,
    image_bytes: bytes | None = None,
    *,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    webhook_name: str = "BRIEF",
    timeout: float = 15.0,
) -> bool:
    """Resolve the channel's BRIEF webhook and PATCH its avatar via Bot auth."""
    bot_token = _resolve_discord_bot_token(secrets_path=secrets_path)
    if not bot_token:
        logger.warning("DISCORD_BOT_TOKEN not configured; cannot update BRIEF webhook avatar.")
        return False

    webhook_url = resolve_or_create_brief_webhook(
        channel_id,
        bot_token=bot_token,
        webhook_name=webhook_name,
        secrets_path=secrets_path,
        timeout=timeout,
    )
    if not webhook_url:
        return False

    webhook_id = _extract_webhook_id_from_url(webhook_url)
    if not webhook_id:
        logger.warning("Could not extract webhook_id from resolved BRIEF webhook URL.")
        return False

    png_bytes = generate_brief_avatar_png() if image_bytes is None else bytes(image_bytes)
    if not png_bytes:
        logger.warning("Empty avatar image bytes; skipping BRIEF webhook avatar update.")
        return False

    encoded = base64.b64encode(png_bytes).decode("ascii")
    patch_url = f"{_DISCORD_API_BASE}/webhooks/{webhook_id}"
    body = json.dumps({"avatar": f"data:image/png;base64,{encoded}"}).encode("utf-8")
    req = urllib.request.Request(
        patch_url,
        data=body,
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="PATCH",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Failed to update BRIEF webhook avatar for webhook %s: %s", webhook_id, exc)
        return False


def _post_discord_bot_message(
    channel_id: int,
    content: str,
    *,
    bot_token: str,
    embeds: Sequence[Mapping[str, Any]] | None = None,
    components: Sequence[Mapping[str, Any]] | None = None,
    timeout: float = 15.0,
    strip_push_preview: bool = True,
) -> bool:
    if not bot_token:
        logger.warning("DISCORD_BOT_TOKEN not configured; cannot deliver BRIEF message.")
        return False
    url = f"{_DISCORD_API_BASE}/channels/{int(channel_id)}/messages"
    embed_list = [dict(e) for e in embeds] if embeds else []
    component_list = [dict(c) for c in components] if components else []
    initial_content, needs_restore = _prepare_push_preview_content(
        content,
        strip_push_preview=strip_push_preview,
    )
    needs_embed_restore = False
    payload: dict[str, Any] = {}
    if strip_push_preview and not content and embed_list:
        embed_preview = _extract_embed_push_preview(embed_list)
        if embed_preview:
            payload["content"] = embed_preview
            payload["allowed_mentions"] = {"parse": []}
            needs_embed_restore = True
    if not needs_embed_restore:
        if initial_content or not embed_list:
            payload["content"] = initial_content
        if embed_list:
            payload["embeds"] = embed_list
        if component_list:
            payload["components"] = component_list
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_resp = resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Failed to deliver BRIEF message to channel %s: %s", channel_id, exc)
        return False

    if needs_restore or needs_embed_restore:
        msg_id = _extract_message_id(raw_resp)
        if msg_id:
            patch_payload = _build_push_preview_patch_payload(
                "" if needs_embed_restore else content,
                embeds=embed_list if embed_list else None,
                components=component_list if component_list else None,
            )
            _patch_discord_markdown_restore(
                f"{url}/{urllib.parse.quote(msg_id, safe='')}",
                patch_payload,
                bot_token=bot_token,
                timeout=timeout,
                context_label=f"channel {channel_id} message {msg_id}",
            )
    return True


def dispatch_brief_discord_message(
    channel_id: int,
    content: str,
    *,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    use_webhook: bool = True,
    webhook_name: str = "BRIEF",
    webhook_avatar_url: str = "",
    embeds: Sequence[Mapping[str, Any]] | None = None,
    components: Sequence[Mapping[str, Any]] | None = None,
    timeout: float = 15.0,
    strip_push_preview: bool = True,
) -> bool:
    """Post a message to #brief via dedicated webhook with bot-token fallback."""
    bot_token = _resolve_discord_bot_token(secrets_path=secrets_path)
    if not use_webhook:
        return _post_discord_bot_message(
            channel_id,
            content,
            bot_token=bot_token,
            embeds=embeds,
            components=components,
            timeout=timeout,
            strip_push_preview=strip_push_preview,
        )

    clean_name = str(webhook_name or "").strip() or "BRIEF"
    clean_avatar = str(webhook_avatar_url or "").strip()
    embed_list = [dict(e) for e in embeds] if embeds else []
    component_list = [dict(c) for c in components] if components else []
    payload: dict[str, Any] = {
        "username": clean_name,
    }
    if content or not embed_list:
        payload["content"] = content
    if embed_list:
        payload["embeds"] = embed_list
    if component_list:
        payload["components"] = component_list
    if clean_avatar:
        payload["avatar_url"] = clean_avatar

    raw_override = _resolve_discord_webhook_url_override(secrets_path=secrets_path)
    has_static_override = bool(raw_override and _is_valid_discord_webhook_url(raw_override))
    if raw_override and not has_static_override:
        logger.warning(
            "Ignoring invalid BRIEF_DISCORD_WEBHOOK_URL override; expected https://discord.com/api/..."
        )

    webhook_url = (
        raw_override
        if has_static_override
        else resolve_or_create_brief_webhook(
            channel_id,
            bot_token=bot_token,
            webhook_name=clean_name,
            secrets_path=secrets_path,
            timeout=timeout,
            force_refresh=False,
        )
    )
    if webhook_url:
        ok, status_code = _post_discord_webhook_message(
            webhook_url,
            payload,
            timeout=timeout,
            strip_push_preview=strip_push_preview,
        )
        if ok:
            return True
        if status_code in (401, 404) and not has_static_override:
            cache_key = (int(channel_id), clean_name.lower())
            with _WEBHOOK_CACHE_LOCK:
                _WEBHOOK_URL_CACHE.pop(cache_key, None)
            refreshed_url = resolve_or_create_brief_webhook(
                channel_id,
                bot_token=bot_token,
                webhook_name=clean_name,
                secrets_path=secrets_path,
                timeout=timeout,
                force_refresh=True,
            )
            if refreshed_url:
                retry_ok, _ = _post_discord_webhook_message(
                    refreshed_url,
                    payload,
                    timeout=timeout,
                    strip_push_preview=strip_push_preview,
                )
                if retry_ok:
                    return True

    if not bot_token:
        return False
    return _post_discord_bot_message(
        channel_id,
        content,
        bot_token=bot_token,
        embeds=embeds,
        components=components,
        timeout=timeout,
        strip_push_preview=strip_push_preview,
    )


def _normalize_channel_id(channel_id: Any) -> int:
    if isinstance(channel_id, bool):
        return 0
    try:
        ch_id = int(channel_id)
    except (TypeError, ValueError):
        return 0
    return max(0, ch_id)


def send_brief_typing_indicator(
    channel_id: int,
    *,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    timeout: float = 5.0,
) -> bool:
    """Trigger a Discord typing indicator in the target channel (best-effort)."""
    ch_id = _normalize_channel_id(channel_id)
    if ch_id <= 0:
        return False

    bot_token = _resolve_discord_bot_token(secrets_path=secrets_path)
    if not bot_token:
        return False

    url = f"{_DISCORD_API_BASE}/channels/{ch_id}/typing"
    req = urllib.request.Request(
        url,
        data=b"",
        headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": _DISCORD_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        logger.debug("Failed to send BRIEF typing indicator to channel %s: %s", ch_id, exc)
        return False


class BriefTypingHeartbeat:
    """Context manager that keeps Discord's ~10s typing indicator alive on a background thread."""

    def __init__(
        self,
        channel_id: int,
        *,
        secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
        dry_run: bool = False,
        interval_seconds: float = 7.0,
        timeout: float = 5.0,
    ) -> None:
        self._channel_id = _normalize_channel_id(channel_id)
        self._secrets_path = secrets_path
        self._dry_run = bool(dry_run)
        self._interval_seconds = max(float(interval_seconds), 0.01)
        self._timeout = float(timeout)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _run_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._interval_seconds):
            try:
                send_brief_typing_indicator(
                    self._channel_id,
                    secrets_path=self._secrets_path,
                    timeout=self._timeout,
                )
            except Exception:
                logger.debug("Ignoring error in BRIEF typing heartbeat loop", exc_info=True)

    def __enter__(self) -> Self:
        if self._dry_run or self._channel_id <= 0:
            return self
        self._stop_event.clear()
        try:
            send_brief_typing_indicator(
                self._channel_id,
                secrets_path=self._secrets_path,
                timeout=self._timeout,
            )
        except Exception:
            logger.debug("Ignoring error on initial BRIEF typing indicator", exc_info=True)
        thread = threading.Thread(
            target=self._run_loop,
            name=f"brief-typing-{self._channel_id}",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> bool:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=1.0)
        return False


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_cursors_safely(cursors_path: Path) -> dict[str, Any]:
    if not cursors_path.is_file():
        return {}
    try:
        raw = cursors_path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        return dict(data) if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _discover_heartbeat_files(heartbeats_dir: Path) -> dict[str, list[Path]]:
    discovered: dict[str, list[Path]] = {}
    if not heartbeats_dir.is_dir():
        return discovered
    try:
        entries = list(heartbeats_dir.iterdir())
    except OSError:
        return discovered

    for entry in entries:
        if entry.name.startswith(".") or not entry.is_file():
            continue
        if entry.suffix not in {".hb", ".ts"}:
            continue
        discovered.setdefault(entry.stem, []).append(entry)

    # Sort each component's candidate files newest-mtime first (.hb preferred on tie).
    for name, paths in discovered.items():
        paths.sort(
            key=lambda p: (
                p.stat().st_mtime if p.exists() else 0.0,
                1 if p.suffix == ".hb" else 0,
            ),
            reverse=True,
        )
        discovered[name] = paths
    return discovered


def _parse_heartbeat_file(path: Path) -> tuple[float | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return None, f"unreadable heartbeat file {path.name}: {exc}"
    if not raw:
        return None, f"empty heartbeat file {path.name}"
    try:
        ts = float(raw)
    except ValueError:
        return None, f"corrupt heartbeat timestamp in {path.name}: {raw[:40]!r}"
    if math.isnan(ts) or math.isinf(ts):
        return None, f"non-finite heartbeat timestamp in {path.name}"
    return ts, None


def _open_readonly_sqlite(db_path: Path, timeout: float = 1.5) -> sqlite3.Connection:
    resolved = Path(db_path).resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={max(100, int(timeout * 1000))};")
    return conn


def _count_pending_spool_files(pending_dir: Path) -> int:
    if not pending_dir.is_dir():
        return 0
    try:
        return sum(
            1
            for entry in pending_dir.iterdir()
            if entry.is_file()
            and not entry.name.startswith(".")
            and not entry.name.endswith(".tmp")
            and entry.suffix.lower() == ".json"
        )
    except OSError:
        return 0


def _list_failed_safely(
    queue: BriefQueue | None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    if queue is not None:
        if isinstance(queue, BriefQueue) and not queue.db_path.exists():
            return []
        return list(queue.list_failed_events())

    if db_path is None or not db_path.is_file():
        return []
    try:
        conn = _open_readonly_sqlite(db_path)
    except (sqlite3.Error, OSError, ValueError):
        return []
    try:
        rows = conn.execute(
            """
            SELECT * FROM events
            WHERE status = 'failed'
            ORDER BY updated_at DESC, id DESC
            LIMIT 50
            """
        ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            if "trusted" in item:
                item["trusted"] = bool(item.get("trusted"))
            results.append(item)
        return results
    except (sqlite3.Error, OSError, ValueError):
        return []
    finally:
        conn.close()


def _is_router_expected(
    queue: BriefQueue | None,
    now_ts: float,
    router_interval: float,
    db_path: Path | None = None,
) -> bool:
    if isinstance(queue, BriefQueue):
        if not queue.db_path.exists():
            return False
        try:
            with queue._tx() as conn:
                row = conn.execute(
                    """
                    SELECT MIN(received_at) AS oldest_ts
                    FROM events
                    WHERE status IN ('pending', 'delivering')
                    """
                ).fetchone()
            if row is not None and row["oldest_ts"] is not None:
                return (now_ts - float(row["oldest_ts"])) > (3.0 * router_interval)
        except Exception:  # noqa: BLE001
            return False
        return False

    if queue is None and db_path is not None and db_path.is_file():
        try:
            conn = _open_readonly_sqlite(db_path)
        except (sqlite3.Error, OSError, ValueError):
            return False
        try:
            row = conn.execute(
                """
                SELECT MIN(received_at) AS oldest_ts
                FROM events
                WHERE status IN ('pending', 'delivering')
                """
            ).fetchone()
            if row is not None and row["oldest_ts"] is not None:
                return (now_ts - float(row["oldest_ts"])) > (3.0 * router_interval)
        except (sqlite3.Error, OSError, ValueError):
            return False
        finally:
            conn.close()
    return False


def check_brief_health(
    config: BriefConfig,
    queue: BriefQueue | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect heartbeats (`*.hb` / `*.ts`) and failed inbox rows without calling any LLM."""
    now_ts = time.time() if now is None else float(now)
    runtime_mode = str(getattr(config, "runtime_mode", "all") or "all").strip().lower()
    router_interval = max(float(config.router_interval_seconds), 60.0)

    component_intervals: dict[str, float] = {
        "gmail_watcher": float(config.gmail_interval_seconds),
        "calendar_watcher": float(config.calendar_interval_seconds),
        "router": router_interval,
        "reader": router_interval,
        "gate": router_interval,
    }

    discovered = _discover_heartbeat_files(config.heartbeats_dir)
    if runtime_mode == "reader":
        discovered.pop("gate", None)

    cursors = _load_cursors_safely(config.cursors_path)
    expected_components: set[str] = set()
    if str(cursors.get("gmail_history_id") or "").strip():
        expected_components.add("gmail_watcher")
    if str(cursors.get("calendar_sync_token") or "").strip():
        expected_components.add("calendar_watcher")
    if _is_router_expected(queue, now_ts, router_interval, db_path=config.db_path):
        expected_components.add("router")
    if runtime_mode in {"reader", "gate"} and (
        "gmail_watcher" in expected_components
        or "calendar_watcher" in expected_components
        or "router" in expected_components
    ):
        expected_components.add("reader")

    base_components = list(_KNOWN_COMPONENTS)
    if runtime_mode in {"reader", "gate"} and "reader" not in base_components:
        base_components.append("reader")
    all_names = base_components + sorted(
        name for name in discovered if name not in base_components
    )

    heartbeats: dict[str, dict[str, Any]] = {}
    stale_heartbeats: list[str] = []
    corrupt_heartbeats: list[str] = []
    missing_heartbeats: list[str] = []
    issues: list[str] = []

    for name in all_names:
        interval = component_intervals.get(
            name,
            max(float(config.router_interval_seconds), 60.0),
        )
        max_age = 3.0 * interval
        candidates = discovered.get(name, [])

        if not candidates:
            is_expected = name in expected_components
            if is_expected:
                missing_heartbeats.append(name)
                issues.append(
                    f"Heartbeat missing for expected component '{name}' "
                    f"(threshold {max_age:.0f}s)."
                )
            heartbeats[name] = {
                "status": "missing" if is_expected else "not_started",
                "expected": is_expected,
                "healthy": not is_expected,
                "interval_seconds": interval,
                "max_age_seconds": max_age,
                "timestamp": None,
                "age_seconds": None,
                "path": None,
            }
            continue

        chosen_path = candidates[0]
        ts, parse_err = _parse_heartbeat_file(chosen_path)
        if parse_err is not None or ts is None:
            corrupt_heartbeats.append(name)
            issues.append(f"Corrupt heartbeat for '{name}': {parse_err}")
            heartbeats[name] = {
                "status": "corrupt",
                "expected": name in expected_components,
                "healthy": False,
                "interval_seconds": interval,
                "max_age_seconds": max_age,
                "timestamp": None,
                "age_seconds": None,
                "path": str(chosen_path),
                "error": parse_err,
            }
            continue

        age_seconds = max(0.0, now_ts - ts)
        is_stale = age_seconds > max_age
        if is_stale:
            stale_heartbeats.append(name)
            last_pt = _format_pt_timestamp(ts, tz_name=config.timezone)
            issues.append(
                f"Stale heartbeat for '{name}': age {age_seconds:.0f}s > "
                f"{max_age:.0f}s (3x {interval:.0f}s), last seen {last_pt}."
            )

        heartbeats[name] = {
            "status": "stale" if is_stale else "ok",
            "expected": True,
            "healthy": not is_stale,
            "interval_seconds": interval,
            "max_age_seconds": max_age,
            "timestamp": ts,
            "timestamp_pt": _format_pt_timestamp(ts, tz_name=config.timezone),
            "age_seconds": age_seconds,
            "path": str(chosen_path),
        }

    failed_events = _list_failed_safely(queue, db_path=config.db_path)
    if failed_events:
        issues.append(f"{len(failed_events)} failed event(s) in BRIEF inbox queue.")

    healthy = (
        not stale_heartbeats
        and not corrupt_heartbeats
        and not missing_heartbeats
        and not failed_events
    )

    report: dict[str, Any] = {
        "healthy": healthy,
        "runtime_mode": runtime_mode,
        "checked_at": now_ts,
        "checked_at_pt": _format_pt_timestamp(now_ts, tz_name=config.timezone),
        "kill_switch_active": is_kill_switch_active(config),
        "heartbeats": heartbeats,
        "stale_heartbeats": stale_heartbeats,
        "corrupt_heartbeats": corrupt_heartbeats,
        "missing_heartbeats": missing_heartbeats,
        "failed_events": failed_events,
        "failed_count": len(failed_events),
        "issues": issues,
    }
    if config.outbox_pending_dir.is_dir():
        report["outbox_pending_count"] = _count_pending_spool_files(config.outbox_pending_dir)
    if config.receipts_pending_dir.is_dir():
        report["receipts_pending_count"] = _count_pending_spool_files(config.receipts_pending_dir)
    return report


def _load_alert_state(state_path: Path) -> dict[str, dict[str, Any]]:
    if not state_path.is_file():
        return {}
    try:
        raw = state_path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    alerts = data.get("alerts")
    if not isinstance(alerts, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in alerts.items():
        if isinstance(key, str) and isinstance(val, dict):
            cleaned[key] = dict(val)
    return cleaned


def post_brief_alert(
    message: str,
    channel_id: int = DEFAULT_CHANNEL_ID,
    dry_run: bool = False,
    state_path: Path | str | None = None,
    cooldown_seconds: int = 1800,
    *,
    dedupe_key: str | None = None,
    now: float | None = None,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
    timeout: float = 15.0,
    use_webhook: bool = True,
    webhook_name: str = "BRIEF",
    webhook_avatar_url: str = "",
) -> bool:
    """Post a plain-text alert to #brief via Discord webhook/REST API with cooldown dedupe."""
    formatted = _format_plain_alert(message, max_chars=_MAX_ALERT_CHARS)
    if not formatted:
        return False

    now_ts = time.time() if now is None else float(now)
    resolved_state = (
        Path(state_path)
        if state_path is not None
        else (DEFAULT_STATE_DIR / "watchdog_alert_state.json")
    )

    key_source = f"{int(channel_id)}:{dedupe_key if dedupe_key is not None else formatted}"
    alert_hash = hashlib.sha256(key_source.encode("utf-8")).hexdigest()[:24]

    alerts = _load_alert_state(resolved_state)
    previous = alerts.get(alert_hash)
    if previous is not None and cooldown_seconds > 0:
        try:
            last_sent = float(previous.get("last_sent_at", 0.0))
        except (TypeError, ValueError):
            last_sent = 0.0
        if (now_ts - last_sent) < float(cooldown_seconds):
            return False

    if not dry_run and not dispatch_brief_discord_message(
        int(channel_id),
        formatted,
        secrets_path=secrets_path,
        use_webhook=use_webhook,
        webhook_name=webhook_name,
        webhook_avatar_url=webhook_avatar_url,
        timeout=timeout,
        strip_push_preview=False,
    ):
        return False

    retention = max(float(cooldown_seconds) * 2.0, 86400.0)
    pruned: dict[str, dict[str, Any]] = {}
    for key, entry in alerts.items():
        try:
            ts = float(entry.get("last_sent_at", 0.0))
        except (TypeError, ValueError):
            continue
        if (now_ts - ts) <= retention:
            pruned[key] = entry

    pruned[alert_hash] = {
        "last_sent_at": now_ts,
        "channel_id": int(channel_id),
        "preview": formatted[:120],
    }
    _atomic_write_json(resolved_state, {"alerts": pruned})
    return True


def _build_watchdog_alert(health: Mapping[str, Any], tz_name: str) -> tuple[str, str]:
    checked_pt = str(health.get("checked_at_pt") or _format_pt_timestamp(None, tz_name=tz_name))
    lines = [f"[BRIEF Watchdog] Health issue detected at {checked_pt}"]

    hb_map: Mapping[str, Any] = health.get("heartbeats") or {}
    for name in health.get("stale_heartbeats") or ():
        info = hb_map.get(name, {})
        age = info.get("age_seconds")
        limit = info.get("max_age_seconds")
        age_str = f"{float(age):.0f}s" if age is not None else "unknown"
        limit_str = f"{float(limit):.0f}s" if limit is not None else "unknown"
        lines.append(f"- Stale heartbeat: {name} (age {age_str} > {limit_str})")

    for name in health.get("corrupt_heartbeats") or ():
        info = hb_map.get(name, {})
        lines.append(f"- Corrupt heartbeat: {name} ({info.get('error', 'invalid')})")

    for name in health.get("missing_heartbeats") or ():
        lines.append(f"- Missing expected heartbeat: {name}")

    failed_events = list(health.get("failed_events") or ())
    if failed_events:
        lines.append(f"- Failed queue events: {len(failed_events)}")
        for ev in failed_events[:3]:
            ev_id = ev.get("id")
            tag = str(ev.get("target_tag") or ev.get("source") or "unknown")
            err = str(ev.get("error") or "unknown error").replace("\n", " ").strip()
            if len(err) > 120:
                err = err[:117] + "..."
            lines.append(f"  * event #{ev_id} [{tag}]: {err}")

    failed_ids = sorted(int(ev["id"]) for ev in failed_events if ev.get("id") is not None)
    dedupe_payload = json.dumps(
        {
            "stale": sorted(health.get("stale_heartbeats") or ()),
            "corrupt": sorted(health.get("corrupt_heartbeats") or ()),
            "missing": sorted(health.get("missing_heartbeats") or ()),
            "failed_ids": failed_ids,
        },
        sort_keys=True,
    )
    return _format_plain_alert("\n".join(lines)), dedupe_payload


def run_watchdog(
    config: BriefConfig,
    queue: BriefQueue | None = None,
    dry_run: bool = False,
    now: float | None = None,
    *,
    cooldown_seconds: int = 1800,
    state_path: Path | str | None = None,
    secrets_path: Path | str | None = DEFAULT_SECRETS_PATH,
) -> dict[str, Any]:
    """Run health check and dispatch a deduplicated alert to #brief if unhealthy."""
    now_ts = time.time() if now is None else float(now)
    health = check_brief_health(config, queue, now=now_ts)
    if health["healthy"]:
        return {
            "healthy": True,
            "health": health,
            "alert_dispatched": False,
            "alert_suppressed": False,
            "alert_message": None,
        }

    alert_message, dedupe_key = _build_watchdog_alert(health, tz_name=config.timezone)
    resolved_state = (
        Path(state_path)
        if state_path is not None
        else (config.state_dir / "watchdog_alert_state.json")
    )
    dispatched = post_brief_alert(
        alert_message,
        channel_id=config.channel_id,
        dry_run=dry_run,
        state_path=resolved_state,
        cooldown_seconds=cooldown_seconds,
        dedupe_key=dedupe_key,
        now=now_ts,
        secrets_path=secrets_path,
        use_webhook=config.use_webhook,
        webhook_name=config.webhook_name,
        webhook_avatar_url=config.webhook_avatar_url,
    )
    return {
        "healthy": False,
        "health": health,
        "alert_dispatched": dispatched,
        "alert_suppressed": not dispatched,
        "alert_message": alert_message,
    }


def build_parser() -> argparse.ArgumentParser:
    """Build the BRIEF watchdog and Docker healthcheck CLI parser."""
    parser = argparse.ArgumentParser(
        prog="tools.brief.watchdog",
        description="Pure-Python BRIEF heartbeat and healthcheck CLI.",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="Run healthcheck (exit 0 when healthy or kill-switch paused; exit 1 on issues).",
    )
    parser.add_argument("--config", type=Path, default=None, help="Optional BriefConfig TOML path.")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override BRIEF state directory.")
    parser.add_argument("--memory-dir", type=Path, default=None, help="Override BRIEF memory directory.")
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_RUNTIME_MODES),
        default=None,
        help="Override runtime_mode ('all', 'reader', or 'gate').",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for Docker HEALTHCHECK and operator health inspection."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    config_opt = args.config or os.environ.get("BRIEF_CONFIG")
    state_opt = args.state_dir or os.environ.get("BRIEF_STATE_DIR")
    memory_opt = args.memory_dir or os.environ.get("BRIEF_MEMORY_DIR")

    try:
        cfg = BriefConfig.load(
            config_path=config_opt,
            state_dir=state_opt,
            memory_dir=memory_opt,
        )
    except Exception as exc:  # noqa: BLE001
        if args.json:
            print(json.dumps({"ok": False, "healthy": False, "error": str(exc)}, indent=2, sort_keys=True))
        else:
            print(f"BRIEF Healthcheck ERROR: {exc}", file=sys.stderr)
        return 1

    if args.mode is not None:
        cfg = replace(cfg, runtime_mode=str(args.mode).strip().lower())

    health = check_brief_health(cfg, None)
    kill_switch = bool(health.get("kill_switch_active"))
    ok = bool(health.get("healthy")) or kill_switch

    if args.json:
        print(json.dumps({"ok": ok, **health}, indent=2, sort_keys=True))
    elif kill_switch and not health.get("healthy"):
        print(f"BRIEF HEALTHCHECK: PAUSED (kill_switch active, mode={cfg.runtime_mode})")
    elif ok:
        print(
            f"BRIEF HEALTHCHECK: OK (mode={cfg.runtime_mode}, checked_at={health['checked_at_pt']})"
        )
    else:
        issues = "; ".join(str(item) for item in (health.get("issues") or ()))
        print(f"BRIEF HEALTHCHECK: UNHEALTHY (mode={cfg.runtime_mode}): {issues}")

    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
