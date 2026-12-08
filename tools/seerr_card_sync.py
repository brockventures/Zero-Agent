"""Deterministic Seerr -> Discord #media-requests webhook card auto-sync.

Scans recent Seerr webhook cards in Discord #media-requests whose Request Status
is still active ('Processing', 'Pending Approval', or 'Partially Available'),
queries live request/media/season status from Seerr, and edits the webhook
cards in-place via Discord's Edit Webhook Message API.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 30

for _path in [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]:
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from tools.deliver_image import get_discord_token
except ImportError:
    from deliver_image import get_discord_token

try:
    from tools import nas_config
except ImportError:
    import nas_config  # type: ignore[no-redef]

try:
    from tools.now_available_publisher import (
        build_plex_web_url,
        fetch_plex_machine_id,
        find_plex_item,
        publish_seerr_availability,
    )
except ImportError:
    from now_available_publisher import (
        build_plex_web_url,
        fetch_plex_machine_id,
        find_plex_item,
        publish_seerr_availability,
    )

DEFAULT_CHANNEL_ID = 1453427860793463000
DEFAULT_WEBHOOK_ID = "1453553876241350687"
DEFAULT_CALIBRE_CONTAINER = "calibre-web-automated"
DEFAULT_CALIBRE_DB_PATH = "/calibre-library/metadata.db"
DEFAULT_SEERR_404_CACHE_PATH = Path("/workspace/data/seerr_detail_404_cache.json")
SEERR_404_TTL_SECONDS = 30 * 86400
DISCORD_API_BASE = "https://discord.com/api/v10"
PT = ZoneInfo("America/Los_Angeles")
STALE_SEARCH_AGE_SECONDS = 600.0

SYNCABLE_STATUSES = frozenset({
    "processing",
    "pending approval",
    "partially available",
})

TERMINAL_STATUSES = frozenset({
    "available",
    "declined",
    "failed",
})

ARR_ENV_KEYS = {
    "radarr": ("RADARR_BASE_URL", "RADARR_API_KEY"),
    "sonarr": ("SONARR_BASE_URL", "SONARR_API_KEY"),
}

READONLY_EMBED_KEYS = frozenset({
    "type",
    "proxy_url",
    "width",
    "height",
    "placeholder",
    "placeholder_version",
    "flags",
    "content_type",
})

COLOR_AVAILABLE = 3066993
COLOR_PARTIAL = 15965202
COLOR_PROCESSING = 10181046
COLOR_FAILED = 15158332

_TITLE_PREFIX_RE = re.compile(
    r"^(movie|series|tv)\s+request(?:\s+[^:]+)?:\s*(.+)$",
    re.IGNORECASE,
)
_SHELFMARK_TITLE_PREFIX_RE = re.compile(
    r"^(book|audiobook)\s+request(?:\s+[^:]+)?:\s*(.+)$",
    re.IGNORECASE,
)
_BOOK_REQUEST_PREFIX_RE = re.compile(r"^book request", re.IGNORECASE)
_TRAILING_YEAR_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")
_PARENTHETICAL_RE = re.compile(r"\s*(?:\([^)]*\)|\[[^\]]*\])\s*$")
_SUBTITLE_SEP_RE = re.compile(r"\s*(?::|\s[-–—]\s|\(|\[)")
_ETA_RE = re.compile(r"^(?:(\d+)\.)?(\d{1,2}):(\d{2}):(\d{2})(?:\.\d+)?$")
_DISCORD_CDN_ATTACHMENT_PATH_RE = re.compile(r"^/attachments/\d+/\d+/([^/]+)$")
_DISCORD_CDN_HOSTS = frozenset({
    "cdn.discordapp.com",
    "media.discordapp.com",
    "cdn.discordapp.net",
    "media.discordapp.net",
})


def get_seerr_config(env_path: str | Path = "/secrets/env.json") -> tuple[str, str]:
    """Resolve SEERR_BASE_URL and SEERR_API_KEY from environment or secrets file."""
    base_url = (os.environ.get("SEERR_BASE_URL") or "").strip()
    api_key = (os.environ.get("SEERR_API_KEY") or "").strip()

    secrets_file = Path(env_path)
    if (not base_url or not api_key) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if not base_url and data.get("SEERR_BASE_URL"):
                base_url = str(data["SEERR_BASE_URL"]).strip()
            if not api_key and data.get("SEERR_API_KEY"):
                api_key = str(data["SEERR_API_KEY"]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s: %s", secrets_file, exc)

    if not base_url or not api_key:
        raise RuntimeError(
            "Seerr configuration missing: set SEERR_BASE_URL and SEERR_API_KEY "
            "in environment or /secrets/env.json"
        )

    return base_url.rstrip("/"), api_key


def get_arr_config(
    service: str,
    env_path: str | Path = "/secrets/env.json",
) -> tuple[str, str] | None:
    """Resolve Radarr or Sonarr base URL and API key, failing soft if unconfigured."""
    keys = ARR_ENV_KEYS.get((service or "").strip().lower())
    if not keys:
        return None
    url_key, api_key_name = keys

    base_url = (os.environ.get(url_key) or "").strip()
    api_key = (os.environ.get(api_key_name) or "").strip()

    secrets_file = Path(env_path)
    if (not base_url or not api_key) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if not base_url and data.get(url_key):
                base_url = str(data[url_key]).strip()
            if not api_key and data.get(api_key_name):
                api_key = str(data[api_key_name]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s for %s: %s", secrets_file, service, exc)

    if not base_url or not api_key:
        return None

    return base_url.rstrip("/"), api_key


def get_plex_config(
    env_path: str | Path = "/secrets/env.json",
) -> tuple[str, str] | None:
    """Resolve PLEX_BASE_URL and PLEX_TOKEN from environment or secrets file, failing soft."""
    base_url = (os.environ.get("PLEX_BASE_URL") or "").strip()
    token = (os.environ.get("PLEX_TOKEN") or "").strip()

    secrets_file = Path(env_path)
    if (not base_url or not token) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not base_url and data.get("PLEX_BASE_URL"):
                    base_url = str(data["PLEX_BASE_URL"]).strip()
                if not token and data.get("PLEX_TOKEN"):
                    token = str(data["PLEX_TOKEN"]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s for plex: %s", secrets_file, exc)

    if not base_url or not token:
        return None

    return base_url.rstrip("/"), token


def get_shelfmark_config(
    env_path: str | Path = "/secrets/env.json",
) -> tuple[str, str, str] | None:
    """Resolve SHELFMARK_BASE_URL, SHELFMARK_USERNAME, and SHELFMARK_PASSWORD, failing soft."""
    base_url = (os.environ.get("SHELFMARK_BASE_URL") or "").strip()
    username = (os.environ.get("SHELFMARK_USERNAME") or "").strip()
    password = (os.environ.get("SHELFMARK_PASSWORD") or "").strip()

    secrets_file = Path(env_path)
    if (not base_url or not username or not password) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not base_url and data.get("SHELFMARK_BASE_URL"):
                    base_url = str(data["SHELFMARK_BASE_URL"]).strip()
                if not username and data.get("SHELFMARK_USERNAME"):
                    username = str(data["SHELFMARK_USERNAME"]).strip()
                if not password and data.get("SHELFMARK_PASSWORD"):
                    password = str(data["SHELFMARK_PASSWORD"]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s for shelfmark: %s", secrets_file, exc)

    if not base_url or not username or not password:
        return None

    return base_url.rstrip("/"), username, password


def _normalize_title(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"[^a-z0-9]+", " ", ascii_text.lower()).strip()


def _normalize_poster_path(poster: str | None) -> str:
    if not poster:
        return ""
    clean = str(poster).strip()
    if not clean:
        return ""
    if "://" in clean:
        clean = urllib.parse.urlparse(clean).path
    seg = clean.rstrip("/").rsplit("/", 1)[-1]
    return f"/{seg}" if seg else ""


def _parse_iso_ts(ts_str: str | None) -> float | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        return datetime.fromisoformat(ts_str).timestamp()
    except ValueError:
        return None


def _strip_readonly_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_readonly_keys(v)
            for k, v in obj.items()
            if k not in READONLY_EMBED_KEYS
        }
    if isinstance(obj, list):
        return [_strip_readonly_keys(item) for item in obj]
    return obj


def _match_attachment_filename(
    url: Any,
    attachments: list[dict[str, Any]],
) -> str | None:
    """Return attachment filename if url matches a Discord attachment CDN/proxy URL."""
    clean_url = str(url or "").strip()
    if not clean_url or clean_url.startswith("attachment://"):
        return None

    parsed_url = urllib.parse.urlparse(clean_url)
    url_no_query = urllib.parse.urlunparse(parsed_url._replace(query="", fragment=""))
    unquoted_path = urllib.parse.unquote(parsed_url.path).rstrip("/")

    for att in attachments:
        if not isinstance(att, dict):
            continue
        filename = str(att.get("filename") or "").strip()
        if not filename:
            continue

        for key in ("url", "proxy_url"):
            att_link = str(att.get(key) or "").strip()
            if not att_link:
                continue
            if clean_url == att_link:
                return filename
            parsed_att = urllib.parse.urlparse(att_link)
            att_no_query = urllib.parse.urlunparse(parsed_att._replace(query="", fragment=""))
            if url_no_query and url_no_query == att_no_query:
                return filename

        att_id = str(att.get("id") or "").strip()
        if att_id:
            suffix = f"/{att_id}/{filename}"
            if unquoted_path.endswith(suffix) or suffix in parsed_url.path:
                return filename

    return None


def _extract_cdn_attachment_filename(url: Any) -> str | None:
    """Extract filename from a Discord attachment CDN URL, returning None if invalid."""
    clean_url = str(url or "").strip()
    if not clean_url or clean_url.startswith("attachment://"):
        return None

    parsed = urllib.parse.urlparse(clean_url)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.netloc.lower() not in _DISCORD_CDN_HOSTS:
        return None

    match = _DISCORD_CDN_ATTACHMENT_PATH_RE.match(parsed.path)
    if not match:
        return None

    filename = urllib.parse.unquote(match.group(1)).strip()
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    return filename


def _restore_attachment_urls(
    embed: dict[str, Any],
    attachments: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Rewrite Discord attachment CDN URLs in an embed back to attachment://<filename>."""
    if not isinstance(embed, dict):
        return embed
    result = copy.deepcopy(embed)
    att_list = attachments if isinstance(attachments, list) else []

    for section_key, url_key in (
        ("thumbnail", "url"),
        ("image", "url"),
        ("author", "icon_url"),
        ("footer", "icon_url"),
    ):
        section = result.get(section_key)
        if isinstance(section, dict) and section.get(url_key):
            raw_url = section[url_key]
            matched_filename = (
                _match_attachment_filename(raw_url, att_list) if att_list else None
            )
            if not matched_filename:
                matched_filename = _extract_cdn_attachment_filename(raw_url)
            if matched_filename:
                section[url_key] = f"attachment://{matched_filename}"

    return result


def _extract_embed_fields(embed: dict[str, Any]) -> dict[str, str]:
    fields_map: dict[str, str] = {}
    for field in embed.get("fields") or []:
        if isinstance(field, dict) and field.get("name"):
            key = str(field["name"]).strip().lower()
            fields_map[key] = str(field.get("value") or "").strip()
    return fields_map


def _strip_parentheticals(text: str) -> str:
    clean = (text or "").strip()
    while clean:
        stripped = _PARENTHETICAL_RE.sub("", clean).strip()
        if stripped == clean or not stripped:
            break
        clean = stripped
    return clean


def _strip_subtitle(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return ""
    head = _SUBTITLE_SEP_RE.split(clean, maxsplit=1)[0].strip()
    return head or clean


def parse_seerr_embed(embed: dict[str, Any], message_ts: str = "") -> dict[str, Any] | None:
    """Parse a Seerr Discord webhook embed into structured card metadata."""
    if not isinstance(embed, dict):
        return None

    raw_title = (embed.get("title") or "").strip()
    if not raw_title:
        return None

    prefix_match = _TITLE_PREFIX_RE.match(raw_title)
    if not prefix_match:
        return None

    kind = prefix_match.group(1).lower()
    media_type = "movie" if kind == "movie" else "tv"
    title_body = prefix_match.group(2).strip()

    year: int | None = None
    year_match = _TRAILING_YEAR_RE.match(title_body)
    if year_match:
        title = year_match.group(1).strip()
        year = int(year_match.group(2))
    else:
        title = title_body

    fields_map = _extract_embed_fields(embed)

    requested_by = fields_map.get("requested by", "")
    current_status = fields_map.get("request status", "")

    seasons_raw = fields_map.get("requested seasons", "")
    requested_seasons = {int(num) for num in re.findall(r"\d+", seasons_raw)}

    thumb = embed.get("thumbnail") or {}
    thumb_url = thumb.get("url") if isinstance(thumb, dict) else ""
    poster_path = _normalize_poster_path(thumb_url)

    return {
        "media_type": media_type,
        "title": title,
        "year": year,
        "requested_by": requested_by,
        "current_status": current_status,
        "current_progress": fields_map.get("progress", ""),
        "requested_seasons": requested_seasons,
        "poster_path": poster_path,
        "message_ts": message_ts,
    }


def parse_shelfmark_embed(
    embed: dict[str, Any],
    message_ts: str = "",
    author_name: str = "",
) -> dict[str, Any] | None:
    """Parse a Shelfmark Discord webhook embed into structured book card metadata."""
    if not isinstance(embed, dict):
        return None

    clean_author_name = (author_name or "").strip()
    if clean_author_name and "shelfmark" not in clean_author_name.lower():
        return None

    raw_title = (embed.get("title") or "").strip()
    if not raw_title:
        return None

    prefix_match = _SHELFMARK_TITLE_PREFIX_RE.match(raw_title)
    if not prefix_match:
        return None

    kind = prefix_match.group(1).lower()
    title_body = prefix_match.group(2).strip()

    year: int | None = None
    year_match = _TRAILING_YEAR_RE.match(title_body)
    if year_match:
        title = year_match.group(1).strip()
        year = int(year_match.group(2))
    else:
        title = title_body

    if not title:
        return None

    fields_map = _extract_embed_fields(embed)

    thumb = embed.get("thumbnail") or {}
    thumb_url = thumb.get("url") if isinstance(thumb, dict) else ""
    poster_path = _normalize_poster_path(thumb_url)

    return {
        "media_type": "book",
        "request_kind": kind,
        "title": title,
        "year": year,
        "author": fields_map.get("author", ""),
        "requested_by": fields_map.get("requested by", ""),
        "current_status": fields_map.get("request status", ""),
        "current_progress": fields_map.get("progress", ""),
        "requested_seasons": set(),
        "poster_path": poster_path,
        "message_ts": message_ts,
    }


def _author_match_score(card_author: str, book_author: str) -> int:
    """Score author overlap: 3=substring/exact, 2=all tokens overlap, 1=last name, 0=none."""
    c_norm = _normalize_title(card_author)
    b_norm = _normalize_title(book_author)
    if not c_norm or not b_norm:
        return 0
    if c_norm in b_norm or b_norm in c_norm:
        return 3

    c_tokens = [t for t in c_norm.split() if len(t) > 1] or c_norm.split()
    b_tokens = [t for t in b_norm.split() if len(t) > 1] or b_norm.split()
    b_set = set(b_tokens)
    if c_tokens and all(t in b_set for t in c_tokens):
        return 2

    if "," in card_author:
        last_part = _normalize_title(card_author.split(",", 1)[0])
        last_tokens = [t for t in last_part.split() if len(t) > 1] or last_part.split()
        card_last = last_tokens[-1] if last_tokens else ""
    else:
        card_last = c_tokens[-1] if c_tokens else ""

    if card_last and card_last in b_set:
        return 1
    return 0


def match_book_in_calibre(
    card: dict[str, Any],
    calibre_books: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match a parsed Shelfmark book card against Calibre catalog entries."""
    if not card or not calibre_books:
        return None

    raw_card_title = str(card.get("title") or "").strip()
    card_norm = _normalize_title(raw_card_title)
    if not card_norm:
        return None

    card_clean = _normalize_title(_strip_parentheticals(raw_card_title)) or card_norm
    card_base = _normalize_title(_strip_subtitle(raw_card_title))
    card_author = str(card.get("author") or "").strip()

    exact_matches: list[dict[str, Any]] = []
    subtitle_matches: list[dict[str, Any]] = []

    for book in calibre_books:
        if not isinstance(book, dict):
            continue
        raw_book_title = str(book.get("title") or "").strip()
        book_norm = _normalize_title(raw_book_title)
        if not book_norm:
            continue

        book_clean = _normalize_title(_strip_parentheticals(raw_book_title)) or book_norm
        if book_norm == card_norm or book_clean == card_clean:
            exact_matches.append(book)
            continue

        book_base = _normalize_title(_strip_subtitle(raw_book_title))
        if (card_base and book_clean == card_base) or (book_base and card_clean == book_base):
            subtitle_matches.append(book)

    for pool, is_ambiguous in ((exact_matches, False), (subtitle_matches, True)):
        if not pool:
            continue
        if not card_author:
            return pool[0]

        scored: list[tuple[int, dict[str, Any]]] = []
        for book in pool:
            book_author = str(book.get("author") or "").strip()
            score = _author_match_score(card_author, book_author)
            if score > 0:
                scored.append((score, book))
            elif not book_author and not is_ambiguous and len(pool) == 1:
                scored.append((0, book))

        if scored:
            scored.sort(key=lambda pair: pair[0], reverse=True)
            return scored[0][1]

    return None


def resolve_seerr_request_status(
    req: dict[str, Any],
    detail: dict[str, Any] | None = None,
    requested_seasons: set[int] | None = None,
) -> tuple[str, int, str]:
    """Resolve live Seerr request/media/season status to (status_label, color, footer_suffix)."""
    req_status = req.get("status")
    if req_status == 3:
        return ("Declined", COLOR_FAILED, "Declined")
    if req_status == 4:
        return ("Failed", COLOR_FAILED, "Failed")

    media = req.get("media") or {}
    detail_media_info = (detail or {}).get("mediaInfo") or {}
    media_status = media.get("status")
    if media_status is None:
        media_status = detail_media_info.get("status")

    if requested_seasons:
        if req_status == 5:
            return ("Available", COLOR_AVAILABLE, "Available on Plex")

        season_status_map: dict[int, int] = {}
        for entry in req.get("seasons") or []:
            if isinstance(entry, dict) and entry.get("seasonNumber") is not None and entry.get("status") is not None:
                season_status_map[int(entry["seasonNumber"])] = int(entry["status"])

        for entry in detail_media_info.get("seasons") or []:
            if isinstance(entry, dict) and entry.get("seasonNumber") is not None and entry.get("status") is not None:
                sn = int(entry["seasonNumber"])
                st = int(entry["status"])
                if season_status_map.get(sn) != 5:
                    season_status_map[sn] = st

        matched_statuses = [season_status_map[sn] for sn in requested_seasons if sn in season_status_map]
        if matched_statuses:
            if len(matched_statuses) == len(requested_seasons) and all(st == 5 for st in matched_statuses):
                return ("Available", COLOR_AVAILABLE, "Available on Plex")
            if any(st in (4, 5) for st in matched_statuses):
                return ("Partially Available", COLOR_PARTIAL, "Partially Available on Plex")
            if req_status == 1:
                return ("Pending Approval", COLOR_PROCESSING, "Pending Approval")
            return ("Processing", COLOR_PROCESSING, "Processing")

    if req_status == 5 or media_status == 5:
        return ("Available", COLOR_AVAILABLE, "Available on Plex")
    if media_status == 4:
        return ("Partially Available", COLOR_PARTIAL, "Partially Available on Plex")
    if req_status == 1:
        return ("Pending Approval", COLOR_PROCESSING, "Pending Approval")
    return ("Processing", COLOR_PROCESSING, "Processing")


def _extract_candidate(cand: Any) -> dict[str, Any]:
    """Normalize a candidate entry (raw request, (req, detail) tuple, or {request, detail})."""
    if isinstance(cand, tuple) and len(cand) == 2:
        req, detail = cand
    elif isinstance(cand, dict) and isinstance(cand.get("request"), dict):
        req = cand["request"]
        detail = cand.get("detail")
    elif isinstance(cand, dict):
        req = cand
        detail = cand.get("detail") or cand.get("_detail")
    else:
        return {}

    media = req.get("media") or {}
    detail = detail or {}
    media_type = str(media.get("mediaType") or req.get("type") or cand.get("media_type") if isinstance(cand, dict) else media.get("mediaType") or req.get("type") or "").strip().lower()
    if media_type == "series":
        media_type = "tv"

    poster_raw = detail.get("posterPath") or media.get("posterPath") or (cand.get("posterPath") if isinstance(cand, dict) else "")
    poster_path = _normalize_poster_path(poster_raw)

    title = (
        detail.get("title")
        or detail.get("name")
        or media.get("title")
        or media.get("name")
        or (cand.get("title") if isinstance(cand, dict) else "")
        or ""
    )
    date_str = (
        detail.get("releaseDate")
        or detail.get("firstAirDate")
        or media.get("releaseDate")
        or media.get("firstAirDate")
        or ""
    )
    year: int | None = None
    if isinstance(date_str, str) and len(date_str) >= 4 and date_str[:4].isdigit():
        year = int(date_str[:4])

    req_by = req.get("requestedBy") or {}
    requesters: set[str] = set()
    if isinstance(req_by, dict):
        for key in ("displayName", "plexUsername", "username", "jellyfinUsername"):
            val = req_by.get(key)
            if val:
                requesters.add(str(val).strip().lower())

    seasons = {
        int(s["seasonNumber"])
        for s in (req.get("seasons") or [])
        if isinstance(s, dict) and s.get("seasonNumber") is not None
    }

    return {
        "raw": cand,
        "media_type": media_type,
        "poster_path": poster_path.lower(),
        "norm_title": _normalize_title(str(title)),
        "year": year,
        "requesters": requesters,
        "created_ts": _parse_iso_ts(req.get("createdAt")),
        "seasons": seasons,
    }


def _rank_candidate(
    extracted: dict[str, Any],
    card_seasons: set[int],
    card_ts: float | None,
) -> tuple[int, int, float]:
    """Rank tie-breakers: exact season match > season overlap > timestamp proximity."""
    cand_seasons = extracted["seasons"]
    if card_seasons and cand_seasons:
        exact = 1 if cand_seasons == card_seasons else 0
        overlap = len(card_seasons & cand_seasons)
    else:
        exact = 0
        overlap = 0

    cand_ts = extracted["created_ts"]
    if card_ts is not None and cand_ts is not None:
        proximity = -abs(cand_ts - card_ts)
    else:
        proximity = float("-inf")

    return (exact, overlap, proximity)


def match_card_to_request(card: dict[str, Any], candidates: list[Any]) -> Any | None:
    """Match a parsed Discord Seerr card to its corresponding Seerr request candidate."""
    if not card or not candidates:
        return None

    card_type = str(card.get("media_type") or "").strip().lower()
    card_poster = str(card.get("poster_path") or "").strip().lower()
    card_norm_title = _normalize_title(str(card.get("title") or ""))
    card_year = card.get("year")
    card_requester = str(card.get("requested_by") or "").strip().lower()
    card_seasons = set(card.get("requested_seasons") or set())
    card_ts = _parse_iso_ts(card.get("message_ts"))

    extracted_list = [_extract_candidate(c) for c in candidates]
    extracted_list = [e for e in extracted_list if e and e["media_type"] == card_type]
    if not extracted_list:
        return None

    def _requester_matches(ex: dict[str, Any]) -> bool:
        if not card_requester or not ex["requesters"]:
            return True
        return card_requester in ex["requesters"]

    # Pass 1: exact poster_path + media_type (+ requester)
    if card_poster:
        poster_matches = [
            ex for ex in extracted_list
            if ex["poster_path"] and ex["poster_path"] == card_poster and _requester_matches(ex)
        ]
        if poster_matches:
            best = max(poster_matches, key=lambda ex: _rank_candidate(ex, card_seasons, card_ts))
            return best["raw"]

    # Pass 2: normalized title + media_type + year + requester + timestamp proximity
    if card_norm_title:
        title_matches = []
        for ex in extracted_list:
            if ex["norm_title"] != card_norm_title:
                continue
            if card_year is not None and ex["year"] is not None and ex["year"] != card_year:
                continue
            if not _requester_matches(ex):
                continue
            title_matches.append(ex)

        if title_matches:
            best = max(title_matches, key=lambda ex: _rank_candidate(ex, card_seasons, card_ts))
            return best["raw"]

    return None


def render_progress_bar(ratio: float, width: int = 10) -> str:
    """Render a compact Unicode block progress bar clamped to [0.0, 1.0]."""
    if width <= 0:
        return ""
    try:
        val = float(ratio)
    except (TypeError, ValueError):
        val = 0.0
    if not math.isfinite(val):
        val = 0.0
    clamped = max(0.0, min(1.0, val))
    filled = max(0, min(width, round(clamped * width)))
    return "▓" * filled + "░" * (width - filled)


def _parse_eta_seconds(timeleft: str | None) -> int:
    """Parse an Arr TimeSpan string ('HH:MM:SS' or 'D.HH:MM:SS') into whole seconds."""
    if not timeleft or not isinstance(timeleft, str):
        return 0
    match = _ETA_RE.match(timeleft.strip())
    if not match:
        return 0
    days = int(match.group(1) or 0)
    hours = int(match.group(2))
    minutes = int(match.group(3))
    seconds = int(match.group(4))
    return (days * 86400) + (hours * 3600) + (minutes * 60) + seconds


def format_eta(timeleft: str | None) -> str:
    """Format an Arr TimeSpan string into a compact human ETA ('4m', '1h 12m', '<1m', '')."""
    total_seconds = _parse_eta_seconds(timeleft)
    if total_seconds <= 0:
        return ""
    if total_seconds < 60:
        return "<1m"
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h" if hours > 0 else f"{days}d"
    if hours > 0:
        return f"{hours}h {minutes}m" if minutes > 0 else f"{hours}h"
    return f"{minutes}m"


def _to_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _classify_queue_items_detailed(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split Arr queue items into (downloading_or_queued, importing, import_blocked)."""
    downloading: list[dict[str, Any]] = []
    importing: list[dict[str, Any]] = []
    import_blocked: list[dict[str, Any]] = []
    for item in items:
        tracked = str(item.get("trackedDownloadState") or "").strip().lower()
        status = str(item.get("status") or "").strip().lower()
        if tracked == "importblocked":
            import_blocked.append(item)
        elif tracked in ("importpending", "importing") or status == "completed":
            importing.append(item)
        elif tracked not in ("imported", "failed", "failedpending") and status != "failed":
            downloading.append(item)
    return downloading, importing, import_blocked


def _classify_queue_items(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split Arr queue items into (downloading_or_queued, importing)."""
    downloading, importing, _import_blocked = _classify_queue_items_detailed(items)
    return downloading, importing


def _build_downloading_line(downloading_items: list[dict[str, Any]], is_tv: bool) -> str:
    """Render the active Downloading checklist header and compact progress bar lines."""
    total_size = 0.0
    total_left = 0.0
    max_eta_secs = 0
    max_eta_raw: str | None = None

    for item in downloading_items:
        size = max(0.0, _to_float(item.get("size"), 0.0))
        raw_left = item.get("sizeleft")
        left = size if raw_left is None else max(0.0, min(size, _to_float(raw_left, size)))
        total_size += size
        total_left += left

        raw_tl = item.get("timeleft")
        eta_secs = _parse_eta_seconds(raw_tl)
        if eta_secs > max_eta_secs:
            max_eta_secs = eta_secs
            max_eta_raw = raw_tl

    ratio = (total_size - total_left) / total_size if total_size > 0 else 0.0
    ratio = max(0.0, min(1.0, ratio))
    pct = round(ratio * 100)

    details: list[str] = []
    eta_str = format_eta(max_eta_raw)
    if eta_str:
        details.append(eta_str)
    if is_tv and len(downloading_items) > 1:
        details.append(f"{len(downloading_items)} active")
    suffix = f" ({' · '.join(details)})" if details else ""
    header = f"⏳ Downloading{suffix}"
    bar_line = f"{render_progress_bar(ratio)} {pct}%"

    return f"{header}\n{bar_line}"


def _season_file_counts(s_entry: dict[str, Any]) -> tuple[int, int]:
    """Return (file_count, denom) for a Sonarr season entry."""
    stats = s_entry.get("statistics") or {}
    file_count = max(0, _to_int(stats.get("episodeFileCount")) or 0)
    ep_count = _to_int(stats.get("episodeCount"))
    total_ep_count = _to_int(stats.get("totalEpisodeCount"))
    denom = ep_count if (ep_count is not None and ep_count > 0) else (total_ep_count or 0)
    return file_count, max(0, denom)


def _compute_media_progress_with_queue(
    media_type: str,
    req: dict[str, Any],
    detail: dict[str, Any] | None,
    new_status: str,
    requested_seasons: set[int] | None = None,
    radarr_queue: list[dict[str, Any]] | None = None,
    radarr_movies: list[dict[str, Any]] | None = None,
    sonarr_queue: list[dict[str, Any]] | None = None,
    sonarr_series: list[dict[str, Any]] | None = None,
) -> tuple[str | None, bool]:
    """Compute progress checklist text and whether Radarr/Sonarr currently have active queue items."""
    norm_status = (new_status or "").strip().lower()
    if norm_status in TERMINAL_STATUSES or norm_status not in SYNCABLE_STATUSES:
        return None, False

    m_type = (media_type or "").strip().lower()
    if m_type == "series":
        m_type = "tv"

    req_dict = req or {}
    detail_dict = detail or {}
    media = req_dict.get("media") or {}
    detail_media_info = detail_dict.get("mediaInfo") or {}

    tmdb_id = (
        _to_int(media.get("tmdbId"))
        or _to_int(detail_dict.get("id"))
        or _to_int(detail_media_info.get("tmdbId"))
    )
    tvdb_id = (
        _to_int(media.get("tvdbId"))
        or _to_int(detail_media_info.get("tvdbId"))
        or _to_int(detail_dict.get("tvdbId"))
        or _to_int((detail_dict.get("externalIds") or {}).get("tvdbId"))
    )

    req_seasons = set(requested_seasons or set())
    queue_items: list[dict[str, Any]] = []
    has_any_files = False
    all_imported = False
    total_episodes = 0
    downloaded_episodes = 0
    total_seasons = 0
    completed_seasons = 0

    if m_type == "movie":
        matched_movie: dict[str, Any] | None = None
        if tmdb_id is not None:
            for m in radarr_movies or []:
                if isinstance(m, dict) and _to_int(m.get("tmdbId")) == tmdb_id:
                    matched_movie = m
                    break
        matched_movie_id = _to_int(matched_movie.get("id")) if matched_movie else None
        all_imported = bool(matched_movie and matched_movie.get("hasFile"))
        has_any_files = all_imported

        for q in radarr_queue or []:
            if not isinstance(q, dict):
                continue
            q_tmdb = _to_int((q.get("movie") or {}).get("tmdbId")) or _to_int(q.get("tmdbId"))
            q_movie_id = _to_int(q.get("movieId"))
            if (tmdb_id is not None and q_tmdb == tmdb_id) or (
                matched_movie_id is not None and q_movie_id == matched_movie_id
            ):
                queue_items.append(q)
    else:
        matched_series: dict[str, Any] | None = None
        for s in sonarr_series or []:
            if not isinstance(s, dict):
                continue
            if tvdb_id is not None and _to_int(s.get("tvdbId")) == tvdb_id:
                matched_series = s
                break
        if matched_series is None and tmdb_id is not None:
            for s in sonarr_series or []:
                if isinstance(s, dict) and _to_int(s.get("tmdbId")) == tmdb_id:
                    matched_series = s
                    break
        matched_series_id = _to_int(matched_series.get("id")) if matched_series else None

        series_season_nums: set[int] = set()
        if matched_series:
            for s_entry in matched_series.get("seasons") or []:
                if not isinstance(s_entry, dict):
                    continue
                sn = _to_int(s_entry.get("seasonNumber"))
                if sn is not None and sn > 0:
                    series_season_nums.add(sn)
        season_mismatch = bool(
            req_seasons
            and matched_series
            and series_season_nums
            and not (req_seasons & series_season_nums)
        )

        queued_seasons: set[int] = set()
        for q in sonarr_queue or []:
            if not isinstance(q, dict):
                continue
            q_series = q.get("series") or {}
            q_tvdb = _to_int(q_series.get("tvdbId"))
            q_tmdb = _to_int(q_series.get("tmdbId"))
            q_series_id = _to_int(q.get("seriesId"))
            series_matches = (
                (tvdb_id is not None and q_tvdb == tvdb_id)
                or (tmdb_id is not None and q_tmdb == tmdb_id)
                or (matched_series_id is not None and q_series_id == matched_series_id)
            )
            if not series_matches:
                continue
            q_ep = q.get("episode") or {}
            ep_season = _to_int(q_ep.get("seasonNumber"))
            if ep_season is None:
                ep_season = _to_int(q.get("seasonNumber"))
            if (
                req_seasons
                and not season_mismatch
                and ep_season is not None
                and ep_season not in req_seasons
            ):
                continue
            if ep_season is not None:
                queued_seasons.add(ep_season)
            queue_items.append(q)

        relevant_seasons: list[dict[str, Any]] = []
        if matched_series:
            for s_entry in matched_series.get("seasons") or []:
                if not isinstance(s_entry, dict):
                    continue
                sn = _to_int(s_entry.get("seasonNumber"))
                if sn is None:
                    continue
                if season_mismatch:
                    if sn <= 0:
                        continue
                    file_count, denom = _season_file_counts(s_entry)
                    is_monitored = bool(s_entry.get("monitored"))
                    if sn in queued_seasons or (is_monitored and file_count < denom):
                        relevant_seasons.append(s_entry)
                elif req_seasons:
                    if sn in req_seasons:
                        relevant_seasons.append(s_entry)
                elif sn > 0:
                    relevant_seasons.append(s_entry)

        matched_season_nums: set[int] = set()
        for s_entry in relevant_seasons:
            sn = _to_int(s_entry.get("seasonNumber"))
            if sn is not None:
                matched_season_nums.add(sn)
            file_count, denom = _season_file_counts(s_entry)
            total_episodes += denom
            downloaded_episodes += min(file_count, denom) if denom > 0 else file_count
            if denom > 0 and file_count >= denom:
                completed_seasons += 1

        use_req_season_counts = bool(req_seasons) and not season_mismatch
        if relevant_seasons:
            total_seasons = len(req_seasons) if use_req_season_counts else len(relevant_seasons)

        has_any_files = downloaded_episodes > 0
        all_seasons_present = (
            len(matched_season_nums) >= len(req_seasons)
            if use_req_season_counts
            else bool(relevant_seasons)
        )
        all_imported = all_seasons_present and total_episodes > 0 and downloaded_episodes >= total_episodes

    downloading_items, importing_items, import_blocked_items = _classify_queue_items_detailed(queue_items)
    has_active_queue = bool(downloading_items or importing_items or import_blocked_items)

    # Stage 1: Searching
    if norm_status == "pending approval":
        stage_1 = "⬜ Searching"
    elif (
        downloading_items
        or importing_items
        or import_blocked_items
        or has_any_files
        or norm_status == "partially available"
    ):
        stage_1 = "✅ Searching"
    else:
        stage_1 = "⏳ Searching"

    # Stage 2: Downloading
    if all_imported or ((importing_items or import_blocked_items) and not downloading_items):
        stage_2 = "✅ Downloading"
    elif downloading_items:
        stage_2 = _build_downloading_line(downloading_items, is_tv=(m_type == "tv"))
    else:
        stage_2 = "⬜ Downloading"

    # Stage 3: Importing
    if all_imported:
        stage_3 = "✅ Importing"
    elif import_blocked_items:
        stage_3 = "⚠️ Import Blocked"
    elif importing_items:
        stage_3 = "⏳ Importing"
    else:
        stage_3 = "⬜ Importing"

    # Stage 4: Available on Plex
    if all_imported:
        stage_4 = "⏳ Syncing to Plex"
    else:
        stage_4 = "⬜ Available on Plex"

    lines = [stage_1, stage_2, stage_3, stage_4]

    if m_type == "tv":
        if total_episodes > 1:
            ep_ratio = max(0.0, min(1.0, downloaded_episodes / total_episodes))
            ep_pct = round(ep_ratio * 100)
            lines.append(f"Episodes: {downloaded_episodes}/{total_episodes}")
            lines.append(f"{render_progress_bar(ep_ratio)} {ep_pct}%")
        if total_seasons >= 2:
            s_ratio = max(0.0, min(1.0, completed_seasons / total_seasons))
            s_pct = round(s_ratio * 100)
            lines.append(f"Seasons: {completed_seasons}/{total_seasons} complete")
            lines.append(f"{render_progress_bar(s_ratio)} {s_pct}%")

    return "\n".join(lines), has_active_queue


def compute_media_progress(
    media_type: str,
    req: dict[str, Any],
    detail: dict[str, Any] | None,
    new_status: str,
    requested_seasons: set[int] | None = None,
    radarr_queue: list[dict[str, Any]] | None = None,
    radarr_movies: list[dict[str, Any]] | None = None,
    sonarr_queue: list[dict[str, Any]] | None = None,
    sonarr_series: list[dict[str, Any]] | None = None,
) -> str | None:
    """Compute a compact 4-stage progress checklist (and TV episode/season bars) for active cards."""
    progress_text, _ = _compute_media_progress_with_queue(
        media_type=media_type,
        req=req,
        detail=detail,
        new_status=new_status,
        requested_seasons=requested_seasons,
        radarr_queue=radarr_queue,
        radarr_movies=radarr_movies,
        sonarr_queue=sonarr_queue,
        sonarr_series=sonarr_series,
    )
    return progress_text


_SHELFMARK_BUCKET_PRIORITY = (
    "downloading",
    "locating",
    "resolving",
    "queued",
    "complete",
    "error",
)


def _extract_shelfmark_bucket_tasks(raw_bucket: Any) -> list[dict[str, Any]]:
    """Normalize a Shelfmark /api/status bucket (dict-by-id or list-of-dicts) into task dicts."""
    if isinstance(raw_bucket, dict):
        return [t for t in raw_bucket.values() if isinstance(t, dict)]
    if isinstance(raw_bucket, list):
        return [t for t in raw_bucket if isinstance(t, dict)]
    return []


def _format_shelfmark_detail(
    task: dict[str, Any],
    ignore_words: set[str] | None = None,
) -> str:
    """Extract a compact single-line status_message / retry detail from a Shelfmark task."""
    raw_msg = ""
    for key in ("status_message", "error", "error_message", "message", "detail"):
        val = task.get(key)
        if val is not None and str(val).strip():
            raw_msg = str(val).strip()
            break

    clean_msg = re.sub(r"\s+", " ", raw_msg).strip()
    if clean_msg and ignore_words and clean_msg.lower() in ignore_words:
        clean_msg = ""

    retry_num = _to_int(
        task.get("retry_count")
        if task.get("retry_count") is not None
        else task.get("retries")
    )
    if retry_num is not None and retry_num > 0 and "retry" not in clean_msg.lower():
        max_retries = _to_int(task.get("max_retries"))
        retry_label = f"Retry {retry_num}/{max_retries}" if max_retries and max_retries > 0 else f"Retry {retry_num}"
        clean_msg = f"{retry_label} · {clean_msg}" if clean_msg else retry_label

    if len(clean_msg) > 48:
        clean_msg = clean_msg[:45].rstrip() + "..."
    return clean_msg


def _find_shelfmark_task(
    card: dict[str, Any],
    shelfmark_status: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Find the highest-priority matching Shelfmark task for a parsed book card."""
    if not isinstance(shelfmark_status, dict) or not shelfmark_status:
        return None, None

    for bucket_name in _SHELFMARK_BUCKET_PRIORITY:
        tasks = _extract_shelfmark_bucket_tasks(shelfmark_status.get(bucket_name))
        if not tasks:
            continue
        candidates: list[dict[str, Any]] = []
        for task in tasks:
            title = str(
                task.get("title") or task.get("book_title") or task.get("name") or ""
            ).strip()
            if not title:
                continue
            raw_author = task.get("author")
            if raw_author is None:
                raw_author = task.get("authors")
            if isinstance(raw_author, list):
                author = ", ".join(str(a).strip() for a in raw_author if str(a).strip())
            else:
                author = str(raw_author or "").strip()
            candidates.append({"title": title, "author": author, "_task": task})

        matched = match_book_in_calibre(card, candidates)
        if matched and isinstance(matched.get("_task"), dict):
            return bucket_name, matched["_task"]

    return None, None


def compute_book_progress(
    card: dict[str, Any],
    shelfmark_status: dict[str, Any] | None = None,
) -> tuple[str | None, bool]:
    """Compute a 4-stage progress checklist and active-queue flag for a Shelfmark book card."""
    if not isinstance(card, dict) or not card:
        return None, False

    norm_status = str(card.get("current_status") or "").strip().lower()
    if norm_status in TERMINAL_STATUSES or (norm_status and norm_status not in SYNCABLE_STATUSES):
        return None, False

    request_kind = str(card.get("request_kind") or "book").strip().lower()
    avail_label = (
        "Available on Plex Audiobooks"
        if request_kind == "audiobook"
        else "Available in Calibre"
    )

    bucket, task = _find_shelfmark_task(card, shelfmark_status)

    if bucket is None or task is None:
        stage_1 = "⬜ Searching" if norm_status == "pending approval" else "⏳ Searching"
        lines = [stage_1, "⬜ Downloading", "⬜ Importing", f"⬜ {avail_label}"]
        return "\n".join(lines), False

    if bucket == "queued":
        detail = _format_shelfmark_detail(task, ignore_words={"queued", "in queue", "waiting"})
        suffix = f" (Queued · {detail})" if detail else " (Queued)"
        lines = [
            f"⏳ Searching{suffix}",
            "⬜ Downloading",
            "⬜ Importing",
            f"⬜ {avail_label}",
        ]
        return "\n".join(lines), True

    if bucket in ("resolving", "locating"):
        detail = _format_shelfmark_detail(task, ignore_words={"searching", "resolving", "locating"})
        suffix = f" ({detail})" if detail else ""
        lines = [
            f"⏳ Searching{suffix}",
            "⬜ Downloading",
            "⬜ Importing",
            f"⬜ {avail_label}",
        ]
        return "\n".join(lines), True

    if bucket == "downloading":
        raw_prog = task.get("progress")
        if raw_prog is None:
            raw_prog = task.get("percentage") if task.get("percentage") is not None else task.get("percent")
        if isinstance(raw_prog, str):
            raw_prog = raw_prog.strip().rstrip("%").strip()
        pct_float = max(0.0, min(100.0, _to_float(raw_prog, 0.0)))
        ratio = pct_float / 100.0
        pct = round(pct_float)

        detail = _format_shelfmark_detail(task, ignore_words={"downloading", "downloading..."})
        suffix = f" ({detail})" if detail else ""
        stage_2 = f"⏳ Downloading{suffix}\n{render_progress_bar(ratio)} {pct}%"
        lines = [
            "✅ Searching",
            stage_2,
            "⬜ Importing",
            f"⬜ {avail_label}",
        ]
        return "\n".join(lines), True

    if bucket == "complete":
        lines = [
            "✅ Searching",
            "✅ Downloading",
            "⏳ Importing",
            f"⬜ {avail_label}",
        ]
        return "\n".join(lines), True

    # bucket == "error"
    detail = _format_shelfmark_detail(task, ignore_words={"error", "failed"})
    stage_2 = f"⚠️ Download Failed ({detail})" if detail else "⚠️ Download Failed"
    lines = [
        "✅ Searching",
        stage_2,
        "⬜ Importing",
        f"⬜ {avail_label}",
    ]
    return "\n".join(lines), False


def build_updated_embed(
    orig_embed: dict[str, Any],
    new_status: str,
    new_color: int,
    footer_suffix: str,
    now_pt: datetime | None = None,
    progress_text: str | None = None,
    source_label: str = "Seerr",
    title_override: str | None = None,
    action_link: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Return a clean deep-copied Discord embed updated with live status and PT footer."""
    embed = copy.deepcopy(orig_embed)

    if title_override is not None and str(title_override).strip():
        embed["title"] = str(title_override).strip()

    fields = embed.get("fields")
    if not isinstance(fields, list):
        fields = []
        embed["fields"] = fields

    updated_field = False
    for field in fields:
        if isinstance(field, dict) and str(field.get("name") or "").strip().lower() == "request status":
            field["value"] = new_status
            updated_field = True
            break

    if not updated_field:
        fields.append({"name": "Request Status", "value": new_status, "inline": True})

    is_terminal = (new_status or "").strip().lower() in TERMINAL_STATUSES
    clean_progress = (progress_text or "").strip()
    if not is_terminal and clean_progress:
        updated_progress = False
        for field in fields:
            if isinstance(field, dict) and str(field.get("name") or "").strip().lower() == "progress":
                field["value"] = clean_progress
                field["inline"] = False
                updated_progress = True
                break
        if not updated_progress:
            fields.append({"name": "Progress", "value": clean_progress, "inline": False})
    else:
        embed["fields"] = [
            f
            for f in fields
            if not (isinstance(f, dict) and str(f.get("name") or "").strip().lower() == "progress")
        ]

    if (new_status or "").strip().lower() == "available" and action_link:
        raw_label, raw_url = action_link
        clean_label = str(raw_label or "").strip()
        clean_url = str(raw_url or "").strip()
        if clean_label and clean_url:
            link_value = f"[{clean_label}]({clean_url})"
            updated_plex = False
            deduped_fields: list[dict[str, Any]] = []
            for f in embed["fields"]:
                if isinstance(f, dict) and str(f.get("name") or "").strip().lower() == "plex":
                    if not updated_plex:
                        f["name"] = "Plex"
                        f["value"] = link_value
                        f["inline"] = True
                        deduped_fields.append(f)
                        updated_plex = True
                else:
                    deduped_fields.append(f)
            if not updated_plex:
                deduped_fields.append({"name": "Plex", "value": link_value, "inline": True})
            embed["fields"] = deduped_fields

    embed["color"] = new_color

    if now_pt is None:
        dt_pt = datetime.now(PT)
    elif now_pt.tzinfo is None:
        dt_pt = now_pt.replace(tzinfo=PT)
    else:
        dt_pt = now_pt.astimezone(PT)

    pt_str = dt_pt.strftime("%Y-%m-%d %I:%M %p PT")
    clean_source = (source_label or "Seerr").strip() or "Seerr"
    embed["footer"] = {"text": f"Status synced via {clean_source} • {footer_suffix} ({pt_str})"}

    return _strip_readonly_keys(embed)


def _fetch_discord_messages(
    http_client: Any,
    discord_token: str,
    channel_id: int | str,
    limit: int,
) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bot {discord_token}"}
    messages: list[dict[str, Any]] = []
    remaining = max(1, int(limit))
    before: str | None = None

    while remaining > 0:
        batch_size = min(remaining, 100)
        params: dict[str, Any] = {"limit": batch_size}
        if before:
            params["before"] = before

        resp = http_client.get(
            f"{DISCORD_API_BASE}/channels/{channel_id}/messages",
            headers=headers,
            params=params,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list) or not batch:
            break

        messages.extend(batch)
        remaining -= len(batch)
        if len(batch) < batch_size:
            break
        before = batch[-1].get("id")
        if not before:
            break

    return messages


def _fetch_webhook_tokens(
    http_client: Any,
    discord_token: str,
    channel_id: int | str,
) -> dict[str, str]:
    resp = http_client.get(
        f"{DISCORD_API_BASE}/channels/{channel_id}/webhooks",
        headers={"Authorization": f"Bot {discord_token}"},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    webhooks = resp.json()
    tokens: dict[str, str] = {}
    if isinstance(webhooks, list):
        for wh in webhooks:
            if isinstance(wh, dict) and wh.get("id") and wh.get("token"):
                tokens[str(wh["id"])] = str(wh["token"])
    return tokens


def _fetch_seerr_requests(
    http_client: Any,
    seerr_base_url: str,
    seerr_api_key: str,
) -> list[dict[str, Any]]:
    headers = {"X-Api-Key": seerr_api_key}
    all_requests: list[dict[str, Any]] = []

    for page_idx in range(2):
        skip = page_idx * 100
        resp = http_client.get(
            f"{seerr_base_url}/api/v1/request",
            headers=headers,
            params={"take": 100, "skip": skip, "sort": "added"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        results = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(results, list) or not results:
            break

        all_requests.extend(results)
        page_info = payload.get("pageInfo") if isinstance(payload, dict) else None
        total_pages = page_info.get("pages") if isinstance(page_info, dict) else None
        if len(results) < 100 or (total_pages is not None and page_idx + 1 >= int(total_pages)):
            break

    return all_requests


def _resolve_404_cache_path(negative_cache_path: str | Path | None = None) -> Path:
    if negative_cache_path is not None:
        return Path(negative_cache_path)
    env_path = (os.environ.get("SEERR_404_CACHE_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_SEERR_404_CACHE_PATH


def _load_404_cache(path: str | Path | None = None) -> dict[str, float]:
    """Load and prune unexpired Seerr 404 negative cache entries, failing soft."""
    cache_path = _resolve_404_cache_path(path)
    if not cache_path.exists():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.warning("Failed reading Seerr 404 cache %s: %s", cache_path, exc)
        return {}

    if not isinstance(raw, dict):
        return {}

    now = time.time()
    pruned: dict[str, float] = {}
    for k, v in raw.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            ts = float(v)
            if math.isfinite(ts) and (now - ts) < SEERR_404_TTL_SECONDS:
                pruned[str(k)] = ts
    return pruned


def _save_404_cache(path: str | Path | None, data: dict[str, float]) -> None:
    """Persist pruned Seerr 404 negative cache entries to disk, failing soft."""
    cache_path = _resolve_404_cache_path(path)
    now = time.time()
    pruned: dict[str, float] = {}
    for k, v in data.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            ts = float(v)
            if math.isfinite(ts) and (now - ts) < SEERR_404_TTL_SECONDS:
                pruned[str(k)] = ts

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_name(f".{cache_path.name}.tmp")
        tmp_path.write_text(json.dumps(pruned, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(cache_path)
    except OSError as exc:
        logger.warning("Failed writing Seerr 404 cache %s: %s", cache_path, exc)


_SEERR_MISSING_TMDB_MESSAGES = (
    "unable to retrieve series",
    "unable to retrieve movie",
)


def _is_seerr_missing_response(resp: Any) -> bool:
    """Return True if Seerr response indicates a missing upstream TMDB entry."""
    if resp is None:
        return False
    status_code = getattr(resp, "status_code", None)
    if status_code == 404:
        return True
    if status_code != 500:
        return False

    candidates: list[str] = []
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        try:
            payload = json_fn()
            if isinstance(payload, dict):
                msg = payload.get("message")
                if isinstance(msg, str):
                    candidates.append(msg)
        except (ValueError, TypeError, RuntimeError, AttributeError):
            pass

    text = getattr(resp, "text", None)
    if isinstance(text, str) and text:
        candidates.append(text)

    for candidate in candidates:
        lowered = candidate.lower()
        if any(marker in lowered for marker in _SEERR_MISSING_TMDB_MESSAGES):
            return True
    return False


def _fetch_seerr_detail_memoized(
    http_client: Any,
    seerr_base_url: str,
    seerr_api_key: str,
    media_type: str,
    tmdb_id: int | str,
    cache: dict[tuple[str, str], dict[str, Any] | None],
    negative_cache_path: str | Path | None = None,
    negative_cache: dict[str, float] | None = None,
) -> dict[str, Any] | None:
    key = (media_type, str(tmdb_id))
    if key in cache:
        return cache[key]

    neg_key = f"{media_type}:{tmdb_id}"
    resolved_neg_path = _resolve_404_cache_path(negative_cache_path)
    neg_cache = negative_cache if negative_cache is not None else _load_404_cache(resolved_neg_path)
    now = time.time()
    cached_ts = neg_cache.get(neg_key)
    if isinstance(cached_ts, (int, float)) and not isinstance(cached_ts, bool):
        ts = float(cached_ts)
        if math.isfinite(ts) and (now - ts) < SEERR_404_TTL_SECONDS:
            cache[key] = None
            return None
        neg_cache.pop(neg_key, None)

    is_404 = False
    missing_status: int | None = None
    try:
        resp = http_client.get(
            f"{seerr_base_url}/api/v1/{media_type}/{tmdb_id}",
            headers={"X-Api-Key": seerr_api_key},
            timeout=HTTP_TIMEOUT,
        )
        if _is_seerr_missing_response(resp):
            is_404 = True
            missing_status = getattr(resp, "status_code", None)
        resp.raise_for_status()
        if is_404:
            logger.info(
                "Seerr detail %s/%s returned missing-TMDB %s; caching negative entry",
                media_type,
                tmdb_id,
                missing_status if missing_status is not None else 404,
            )
            neg_cache[neg_key] = time.time()
            _save_404_cache(resolved_neg_path, neg_cache)
            cache[key] = None
            return None
        detail = resp.json()
        cache[key] = detail if isinstance(detail, dict) else None
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        exc_resp = getattr(exc, "response", None)
        if _is_seerr_missing_response(exc_resp):
            is_404 = True
            missing_status = getattr(exc_resp, "status_code", None)
        if is_404:
            logger.info(
                "Seerr detail %s/%s returned missing-TMDB %s; caching negative entry",
                media_type,
                tmdb_id,
                missing_status if missing_status is not None else 404,
            )
            neg_cache[neg_key] = time.time()
            _save_404_cache(resolved_neg_path, neg_cache)
        else:
            logger.warning("Failed fetching Seerr detail %s/%s: %s", media_type, tmdb_id, exc)
        cache[key] = None

    return cache[key]


def _fetch_arr_json(
    http_client: Any,
    url: str,
    api_key: str,
    params: dict[str, Any] | None = None,
) -> Any | None:
    """Fetch JSON from a Radarr/Sonarr v3 endpoint, failing soft on network/parse errors."""
    try:
        resp = http_client.get(
            url,
            headers={"X-Api-Key": api_key},
            params=params,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Arr request failed for %s: %s", url, exc)
        return None


def _fetch_radarr_queue(
    http_client: Any,
    base_url: str,
    api_key: str,
) -> list[dict[str, Any]]:
    payload = _fetch_arr_json(
        http_client,
        f"{base_url.rstrip('/')}/api/v3/queue",
        api_key,
        params={"includeMovie": "true", "pageSize": 200},
    )
    records = payload.get("records") if isinstance(payload, dict) else None
    return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []


def _fetch_radarr_movies(
    http_client: Any,
    base_url: str,
    api_key: str,
    tmdb_id: int | str | None = None,
) -> list[dict[str, Any]]:
    params = {"tmdbId": tmdb_id} if tmdb_id is not None else None
    payload = _fetch_arr_json(
        http_client,
        f"{base_url.rstrip('/')}/api/v3/movie",
        api_key,
        params=params,
    )
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def _fetch_sonarr_queue(
    http_client: Any,
    base_url: str,
    api_key: str,
) -> list[dict[str, Any]]:
    payload = _fetch_arr_json(
        http_client,
        f"{base_url.rstrip('/')}/api/v3/queue",
        api_key,
        params={"includeSeries": "true", "includeEpisode": "true", "pageSize": 200},
    )
    records = payload.get("records") if isinstance(payload, dict) else None
    return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []


def _fetch_sonarr_series(
    http_client: Any,
    base_url: str,
    api_key: str,
) -> list[dict[str, Any]]:
    payload = _fetch_arr_json(
        http_client,
        f"{base_url.rstrip('/')}/api/v3/series",
        api_key,
    )
    return [s for s in payload if isinstance(s, dict)] if isinstance(payload, list) else []


def _fetch_calibre_books(
    ssh_runner: Callable[..., tuple[int, str, str]] | None = None,
) -> list[dict[str, str]]:
    """Query Calibre metadata.db in read-only mode on Host 1, failing soft with []."""
    query = (
        "SELECT b.title, COALESCE(GROUP_CONCAT(a.name, ', '), b.author_sort, '') "
        "FROM books b "
        "LEFT JOIN books_authors_link bal ON bal.book = b.id "
        "LEFT JOIN authors a ON a.id = bal.author "
        "GROUP BY b.id"
    )

    local_db_path = (os.environ.get("CALIBRE_METADATA_DB_PATH") or "").strip()
    if local_db_path:
        try:
            conn = sqlite3.connect(f"file:{local_db_path}?mode=ro", uri=True, timeout=5)
            try:
                rows = conn.execute(query).fetchall()
            finally:
                conn.close()
            return [
                {"title": str(r[0] or "").strip(), "author": str(r[1] or "").strip()}
                for r in rows
                if r and str(r[0] or "").strip()
            ]
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Failed reading local Calibre DB %s: %s", local_db_path, exc)
            return []

    container = (os.environ.get("CALIBRE_CONTAINER_NAME") or DEFAULT_CALIBRE_CONTAINER).strip()
    db_path = (os.environ.get("CALIBRE_LIBRARY_DB") or DEFAULT_CALIBRE_DB_PATH).strip()
    db_uri = f"file:{db_path}?mode=ro"
    py_code = (
        "import json, sqlite3; "
        f"c = sqlite3.connect({json.dumps(db_uri)}, uri=True, timeout=5); "
        f"rows = c.execute({json.dumps(query)}).fetchall(); "
        "c.close(); "
        "print(json.dumps([{'title': r[0] or '', 'author': r[1] or ''} for r in rows]))"
    )
    remote_cmd = (
        "PATH=/usr/local/bin:/usr/bin:/bin:$PATH "
        f"docker exec {shlex.quote(container)} python3 -c {shlex.quote(py_code)}"
    )

    runner = ssh_runner or nas_config.run_ssh
    try:
        rc, stdout, stderr = runner(nas_config.HOST_1_IP, remote_cmd, timeout=15)
    except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        logger.warning("Failed running Calibre SSH lookup on Host 1: %s", exc)
        return []

    if rc != 0:
        logger.warning(
            "Calibre SSH lookup returned exit code %s: %s",
            rc,
            (stderr or "").strip()[:200],
        )
        return []

    try:
        payload = json.loads((stdout or "").strip())
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.warning("Failed parsing Calibre catalog JSON: %s", exc)
        return []

    if not isinstance(payload, list):
        logger.warning("Unexpected Calibre catalog payload type: %s", type(payload).__name__)
        return []

    books: list[dict[str, str]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        books.append({
            "title": title,
            "author": str(item.get("author") or "").strip(),
        })
    return books


def _fetch_plex_audiobooks(
    http_client: Any = None,
    section_id: int = 4,
) -> list[dict[str, str]]:
    """Query Plex Audiobooks library section (albums, type=9), failing soft with []."""
    cfg = get_plex_config()
    if not cfg:
        return []
    base_url, token = cfg

    own_session = http_client is None
    client = http_client or requests.Session()
    try:
        resp = client.get(
            f"{base_url}/library/sections/{section_id}/all?type=9",
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed fetching Plex audiobooks from section %s: %s", section_id, exc)
        return []
    finally:
        if own_session and hasattr(client, "close"):
            client.close()

    container = payload.get("MediaContainer") if isinstance(payload, dict) else None
    metadata = container.get("Metadata") if isinstance(container, dict) else None
    if not isinstance(metadata, list):
        return []

    audiobooks: list[dict[str, str]] = []
    for item in metadata:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        audiobooks.append({
            "title": title,
            "author": str(item.get("parentTitle") or "").strip(),
            "rating_key": str(item.get("ratingKey") or "").strip(),
            "thumb": str(item.get("thumb") or "").strip(),
        })
    return audiobooks


def _fetch_shelfmark_status(http_client: Any = None) -> dict[str, Any]:
    """Authenticate to Shelfmark and fetch GET /api/status buckets, failing soft with {}."""
    cfg = get_shelfmark_config()
    if not cfg:
        return {}
    base_url, username, password = cfg

    own_session = http_client is None
    client = http_client or requests.Session()
    try:
        login_resp = client.post(
            f"{base_url}/api/auth/login",
            json={"username": username, "password": password},
            timeout=HTTP_TIMEOUT,
        )
        login_resp.raise_for_status()

        status_resp = client.get(
            f"{base_url}/api/status",
            timeout=HTTP_TIMEOUT,
        )
        status_resp.raise_for_status()
        payload = status_resp.json()
    except (
        requests.RequestException,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        AttributeError,
    ) as exc:
        logger.warning("Failed fetching Shelfmark status: %s", exc)
        return {}
    finally:
        if own_session and hasattr(client, "close"):
            client.close()

    return payload if isinstance(payload, dict) else {}


def _get_cached_plex_machine_id(
    http_client: Any,
    machine_id_cache: list[str | None] | None = None,
) -> tuple[tuple[str, str] | None, str | None]:
    cfg = get_plex_config()
    if not cfg or http_client is None:
        return cfg, None
    if machine_id_cache is not None and machine_id_cache:
        return cfg, machine_id_cache[0]
    machine_id = fetch_plex_machine_id(http_client, cfg[0], cfg[1])
    if machine_id_cache is not None:
        machine_id_cache.append(machine_id)
    return cfg, machine_id


def _build_plex_url_from_rating_key(
    http_client: Any,
    rating_key: str | int | None,
    machine_id_cache: list[str | None] | None = None,
) -> str | None:
    clean_rk = str(rating_key or "").strip()
    if not clean_rk:
        return None
    _cfg, machine_id = _get_cached_plex_machine_id(http_client, machine_id_cache)
    return build_plex_web_url(machine_id, clean_rk)


def _resolve_seerr_plex_url(
    http_client: Any,
    req: dict[str, Any],
    detail: dict[str, Any] | None,
    media_type: str,
    title: str | None,
    year: int | None,
    pub_res: dict[str, Any] | None,
    machine_id_cache: list[str | None],
) -> str | None:
    if isinstance(pub_res, dict):
        pub_url = str(pub_res.get("plex_web_url") or "").strip()
        if pub_url.startswith(("http://", "https://")):
            return pub_url
        pub_rk = str(pub_res.get("rating_key") or "").strip()
        if pub_rk:
            built = _build_plex_url_from_rating_key(http_client, pub_rk, machine_id_cache)
            if built:
                return built

    media_obj = req.get("media") if isinstance(req.get("media"), dict) else {}
    media_url = str(media_obj.get("mediaUrl") or "").strip()
    if media_url.startswith(("http://", "https://")):
        return media_url

    media_rk = str(media_obj.get("ratingKey") or "").strip()
    if media_rk:
        built = _build_plex_url_from_rating_key(http_client, media_rk, machine_id_cache)
        if built:
            return built

    # Fallback lookup when publisher was skipped/already_published without rating_key.
    should_lookup = (
        pub_res is None
        or (isinstance(pub_res, dict) and pub_res.get("reason") == "already_published")
    )
    if should_lookup and http_client is not None:
        cfg, machine_id = _get_cached_plex_machine_id(http_client, machine_id_cache)
        if cfg and machine_id:
            detail_dict = detail if isinstance(detail, dict) else {}
            detail_info = (
                detail_dict.get("mediaInfo")
                if isinstance(detail_dict.get("mediaInfo"), dict)
                else {}
            )
            tmdb_id = (
                _to_int(media_obj.get("tmdbId"))
                or _to_int(detail_dict.get("id"))
                or _to_int(detail_info.get("tmdbId"))
            )
            tvdb_id = (
                _to_int(media_obj.get("tvdbId"))
                or _to_int(detail_info.get("tvdbId"))
                or _to_int(detail_dict.get("tvdbId"))
                or _to_int((detail_dict.get("externalIds") or {}).get("tvdbId"))
            )
            plex_item = find_plex_item(
                http_client,
                cfg[0],
                cfg[1],
                media_type,
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                title=title,
                year=year,
            )
            if plex_item and plex_item.get("ratingKey"):
                return build_plex_web_url(machine_id, str(plex_item["ratingKey"]))

    return None


def _extract_external_book_cover(
    embed: dict[str, Any],
    attachments: list[dict[str, Any]] | None = None,
) -> str | None:
    att_list = attachments if isinstance(attachments, list) else []
    for section_key in ("thumbnail", "image"):
        section = embed.get(section_key)
        if not isinstance(section, dict):
            continue
        raw_url = str(section.get("url") or "").strip()
        if not raw_url or not raw_url.startswith(("http://", "https://")):
            continue
        lowered = raw_url.lower()
        if "cdn.discordapp.com/attachments/" in lowered or "media.discordapp.net/attachments/" in lowered:
            continue
        if att_list and _match_attachment_filename(raw_url, att_list):
            continue
        return raw_url
    return None


def _resolve_seerr_candidates(
    http_client: Any,
    seerr_candidate_items: list[dict[str, Any]],
    strip_stale_search: bool,
    summary: dict[str, Any],
    discord_token: str = "",
    dry_run: bool = False,
    publish_now_available: bool = True,
    negative_cache_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    seerr_base_url, seerr_api_key = get_seerr_config()
    requests_list = _fetch_seerr_requests(http_client, seerr_base_url, seerr_api_key)

    needed_types = {item["card"]["media_type"] for item in seerr_candidate_items}
    detail_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
    resolved_neg_path = _resolve_404_cache_path(negative_cache_path)
    negative_cache = _load_404_cache(resolved_neg_path)
    enriched_candidates: list[dict[str, Any]] = []

    for req in requests_list:
        if not isinstance(req, dict):
            continue
        media = req.get("media") or {}
        media_type = str(media.get("mediaType") or req.get("type") or "").strip().lower()
        if media_type == "series":
            media_type = "tv"
        if media_type not in needed_types:
            continue

        tmdb_id = media.get("tmdbId")
        detail: dict[str, Any] | None = None
        if tmdb_id is not None:
            detail = _fetch_seerr_detail_memoized(
                http_client,
                seerr_base_url,
                seerr_api_key,
                media_type,
                tmdb_id,
                detail_cache,
                negative_cache_path=resolved_neg_path,
                negative_cache=negative_cache,
            )

        enriched_candidates.append({"request": req, "detail": detail})

    resolved_items: list[dict[str, Any]] = []
    need_radarr = False
    need_sonarr = False

    for item in seerr_candidate_items:
        card = item["card"]
        matched = match_card_to_request(card, enriched_candidates)
        if not matched:
            msg_id = str(item["message"].get("id") or "")
            if msg_id:
                summary["tracked_states"][msg_id] = {
                    "status": card["current_status"],
                    "has_active_queue": False,
                    "has_progress": bool(card.get("current_progress")),
                    "updated": False,
                }
            summary["skipped"] += 1
            continue

        req = matched["request"]
        detail = matched["detail"]
        new_status, new_color, footer_suffix = resolve_seerr_request_status(
            req,
            detail=detail,
            requested_seasons=card["requested_seasons"],
        )
        if new_status.strip().lower() in SYNCABLE_STATUSES:
            if card["media_type"] == "movie":
                need_radarr = True
            elif card["media_type"] == "tv":
                need_sonarr = True

        resolved_items.append({
            "item": item,
            "req": req,
            "detail": detail,
            "new_status": new_status,
            "new_color": new_color,
            "footer_suffix": footer_suffix,
        })

    radarr_queue: list[dict[str, Any]] = []
    radarr_movies: list[dict[str, Any]] = []
    if need_radarr:
        radarr_cfg = get_arr_config("radarr")
        if radarr_cfg:
            radarr_url, radarr_key = radarr_cfg
            radarr_queue = _fetch_radarr_queue(http_client, radarr_url, radarr_key)
            radarr_movies = _fetch_radarr_movies(http_client, radarr_url, radarr_key)

    sonarr_queue: list[dict[str, Any]] = []
    sonarr_series: list[dict[str, Any]] = []
    if need_sonarr:
        sonarr_cfg = get_arr_config("sonarr")
        if sonarr_cfg:
            sonarr_url, sonarr_key = sonarr_cfg
            sonarr_queue = _fetch_sonarr_queue(http_client, sonarr_url, sonarr_key)
            sonarr_series = _fetch_sonarr_series(http_client, sonarr_url, sonarr_key)

    pending_updates: list[dict[str, Any]] = []
    machine_id_cache: list[str | None] = []
    for entry in resolved_items:
        item = entry["item"]
        card = item["card"]
        msg = item["message"]
        req = entry["req"]
        detail = entry["detail"]
        new_status = entry["new_status"]
        new_color = entry["new_color"]
        footer_suffix = entry["footer_suffix"]

        progress_text, has_active_queue = _compute_media_progress_with_queue(
            media_type=card["media_type"],
            req=req,
            detail=detail,
            new_status=new_status,
            requested_seasons=card["requested_seasons"],
            radarr_queue=radarr_queue,
            radarr_movies=radarr_movies,
            sonarr_queue=sonarr_queue,
            sonarr_series=sonarr_series,
        )

        if (
            strip_stale_search
            and progress_text is not None
            and not has_active_queue
            and new_status.strip().lower() != "partially available"
        ):
            msg_ts = _parse_iso_ts(card.get("message_ts"))
            if msg_ts is not None and (time.time() - msg_ts) > STALE_SEARCH_AGE_SECONDS:
                progress_text = None

        msg_id = str(msg.get("id") or "")
        state_entry: dict[str, Any] = {
            "status": new_status,
            "has_active_queue": has_active_queue,
            "has_progress": bool(progress_text),
            "updated": False,
        }
        if msg_id:
            summary["tracked_states"][msg_id] = state_entry

        norm_new_status = new_status.strip().lower()
        pub_res: dict[str, Any] | None = None
        if (
            publish_now_available
            and not dry_run
            and norm_new_status in ("available", "partially available")
        ):
            req_for_pub = req
            req_by_obj = req.get("requestedBy")
            has_req_by = isinstance(req_by_obj, dict) and any(
                str(req_by_obj.get(k) or "").strip()
                for k in ("displayName", "plexUsername", "username", "jellyfinUsername")
            )
            if not has_req_by and card.get("requested_by"):
                req_for_pub = {**req, "requestedBy": {"displayName": card["requested_by"]}}
            try:
                pub_res = publish_seerr_availability(
                    http_client=http_client,
                    discord_token=discord_token,
                    req=req_for_pub,
                    detail=detail,
                    requested_seasons=card.get("requested_seasons"),
                    sonarr_series=sonarr_series if card["media_type"] == "tv" else None,
                    dry_run=dry_run,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed publishing #now-available for %s: %s",
                    card.get("title"),
                    exc,
                )

        action_link: tuple[str, str] | None = None
        if norm_new_status == "available":
            plex_url = _resolve_seerr_plex_url(
                http_client=http_client,
                req=req,
                detail=detail,
                media_type=card["media_type"],
                title=card.get("title"),
                year=card.get("year"),
                pub_res=pub_res,
                machine_id_cache=machine_id_cache,
            )
            if plex_url:
                action_link = ("Watch on Plex", plex_url)

        status_changed = new_status.strip().lower() != card["current_status"].strip().lower()
        norm_new_progress = (progress_text or "").strip()
        norm_old_progress = (card.get("current_progress") or "").strip()
        progress_changed = norm_new_progress != norm_old_progress

        if not status_changed and not progress_changed:
            summary["skipped"] += 1
            continue

        pending_updates.append({
            "item": item,
            "state_entry": state_entry,
            "request_id": req.get("id"),
            "new_status": new_status,
            "new_color": new_color,
            "footer_suffix": footer_suffix,
            "progress_text": progress_text,
            "progress_changed": progress_changed,
            "source_label": "Seerr",
            "action_link": action_link,
        })

    return pending_updates


def _resolve_book_candidates(
    book_candidate_items: list[dict[str, Any]],
    calibre_books: list[dict[str, Any]],
    summary: dict[str, Any],
    plex_audiobooks: list[dict[str, Any]] | None = None,
    http_client: Any = None,
    discord_token: str = "",
    dry_run: bool = False,
    publish_now_available: bool = True,
    shelfmark_status: dict[str, Any] | None = None,
    strip_stale_search: bool = True,
) -> list[dict[str, Any]]:
    del discord_token, dry_run, publish_now_available
    pending_updates: list[dict[str, Any]] = []
    machine_id_cache: list[str | None] = []
    for item in book_candidate_items:
        card = item["card"]
        msg = item["message"]
        msg_id = str(msg.get("id") or "")

        matched_source = ""
        matched_book = match_book_in_calibre(card, calibre_books)
        if matched_book:
            matched_source = "calibre"
        elif plex_audiobooks:
            matched_book = match_book_in_calibre(card, plex_audiobooks)
            if matched_book:
                matched_source = "plex"

        if not matched_book:
            progress_text, has_active_queue = compute_book_progress(card, shelfmark_status)
            is_error_progress = bool(progress_text and "⚠️" in progress_text)
            if (
                strip_stale_search
                and progress_text is not None
                and not has_active_queue
                and not is_error_progress
            ):
                msg_ts = _parse_iso_ts(card.get("message_ts"))
                if msg_ts is not None and (time.time() - msg_ts) > STALE_SEARCH_AGE_SECONDS:
                    progress_text = None

            state_entry: dict[str, Any] = {
                "status": card["current_status"],
                "has_active_queue": has_active_queue,
                "has_progress": bool(progress_text),
                "updated": False,
            }
            if msg_id:
                summary["tracked_states"][msg_id] = state_entry

            norm_new_progress = (progress_text or "").strip()
            norm_old_progress = (card.get("current_progress") or "").strip()
            progress_changed = norm_new_progress != norm_old_progress
            if not progress_changed:
                summary["skipped"] += 1
                continue

            current_status = card["current_status"] or "Processing"
            pending_updates.append({
                "item": item,
                "state_entry": state_entry,
                "request_id": None,
                "new_status": current_status,
                "new_color": COLOR_PROCESSING,
                "footer_suffix": current_status,
                "progress_text": progress_text,
                "progress_changed": True,
                "source_label": "Shelfmark",
                "title_override": None,
                "action_link": None,
            })
            continue

        new_status = "Available"
        state_entry = {
            "status": new_status,
            "has_active_queue": False,
            "has_progress": False,
            "updated": False,
        }
        if msg_id:
            summary["tracked_states"][msg_id] = state_entry

        rating_key = ""
        plex_web_url: str | None = None
        title_override: str | None = None
        if matched_source == "plex":
            footer_suffix = "Available on Plex Audiobooks"
            source_label = "Plex"
            orig_title = str(item["embed"].get("title") or "").strip()
            if _BOOK_REQUEST_PREFIX_RE.match(orig_title):
                title_override = _BOOK_REQUEST_PREFIX_RE.sub("Audiobook Request", orig_title, count=1)

            rating_key = str(
                matched_book.get("rating_key") or matched_book.get("ratingKey") or ""
            ).strip()
            if rating_key:
                plex_web_url = _build_plex_url_from_rating_key(
                    http_client, rating_key, machine_id_cache
                )
        else:
            footer_suffix = "Available in Calibre"
            source_label = "Calibre"

        action_link = (
            ("Listen on Plex", plex_web_url)
            if (matched_source == "plex" and plex_web_url)
            else None
        )

        norm_old_progress = (card.get("current_progress") or "").strip()
        pending_updates.append({
            "item": item,
            "state_entry": state_entry,
            "request_id": None,
            "new_status": new_status,
            "new_color": COLOR_AVAILABLE,
            "footer_suffix": footer_suffix,
            "progress_text": None,
            "progress_changed": bool(norm_old_progress),
            "source_label": source_label,
            "title_override": title_override,
            "action_link": action_link,
        })

    return pending_updates


def _apply_webhook_updates(
    http_client: Any,
    discord_token: str,
    channel_id: int | str,
    pending_updates: list[dict[str, Any]],
    dry_run: bool,
    summary: dict[str, Any],
) -> None:
    if not pending_updates:
        return

    webhook_tokens: dict[str, str] = {}
    if not dry_run:
        webhook_tokens = _fetch_webhook_tokens(http_client, discord_token, channel_id)

    for entry in pending_updates:
        item = entry["item"]
        card = item["card"]
        msg = item["message"]
        state_entry = entry["state_entry"]
        new_status = entry["new_status"]

        attachments = msg.get("attachments")
        updated_embed = _restore_attachment_urls(
            build_updated_embed(
                item["embed"],
                new_status=new_status,
                new_color=entry["new_color"],
                footer_suffix=entry["footer_suffix"],
                progress_text=entry["progress_text"],
                source_label=entry["source_label"],
                title_override=entry.get("title_override"),
                action_link=entry.get("action_link"),
            ),
            attachments,
        )

        if not dry_run:
            wh_id = str(msg.get("webhook_id") or "")
            wh_token = webhook_tokens.get(wh_id)
            if not wh_token:
                summary["errors"] += 1
                continue

            payload_embeds = [
                updated_embed
                if i == item["embed_index"]
                else _restore_attachment_urls(
                    _strip_readonly_keys(copy.deepcopy(e)),
                    attachments,
                )
                for i, e in enumerate(msg.get("embeds") or [])
            ]

            try:
                patch_resp = http_client.patch(
                    f"{DISCORD_API_BASE}/webhooks/{wh_id}/{wh_token}/messages/{msg['id']}",
                    headers={"Content-Type": "application/json"},
                    json={"embeds": payload_embeds},
                    timeout=HTTP_TIMEOUT,
                )
                patch_resp.raise_for_status()
                time.sleep(0.4)
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                logger.warning("Failed patching Discord message %s: %s", msg.get("id"), exc)
                summary["errors"] += 1
                continue

        state_entry["updated"] = True
        summary["updated"] += 1
        summary["changes"].append({
            "message_id": str(msg.get("id") or ""),
            "request_id": entry["request_id"],
            "title": card["title"],
            "media_type": card["media_type"],
            "old_status": card["current_status"],
            "new_status": new_status,
            "progress_updated": entry["progress_changed"],
            "dry_run": dry_run,
        })


def sync_seerr_cards(
    channel_id: int | str = DEFAULT_CHANNEL_ID,
    limit: int = 100,
    dry_run: bool = False,
    http_client: Any = None,
    message_ids: set[str] | list[str] | None = None,
    strip_stale_search: bool = True,
    calibre_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
    publish_now_available: bool = True,
    plex_audiobook_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
    shelfmark_status_fetcher: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan Discord webhook cards in #media-requests and sync live statuses from Seerr/Calibre."""
    target_id_set: set[str] | None = None
    if message_ids is not None:
        target_id_set = {
            str(mid).strip()
            for mid in message_ids
            if mid is not None and str(mid).strip()
        }
        if not target_id_set:
            return {
                "scanned": 0,
                "candidates": 0,
                "updated": 0,
                "skipped": 0,
                "errors": 0,
                "changes": [],
                "tracked_states": {},
            }

    own_session = http_client is None
    if own_session:
        http_client = requests.Session()
        retry = Retry(
            total=3,
            connect=3,
            read=3,
            backoff_factor=1.5,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        )
        adapter = HTTPAdapter(max_retries=retry)
        http_client.mount("https://", adapter)
        http_client.mount("http://", adapter)
        if os.environ.get("SEERR_VERIFY_SSL", "").strip().lower() in ("0", "false", "no"):
            http_client.verify = False

    try:
        discord_token = get_discord_token()
        messages = _fetch_discord_messages(http_client, discord_token, channel_id, limit)

        seerr_candidate_items: list[dict[str, Any]] = []
        book_candidate_items: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, dict) or not msg.get("webhook_id"):
                continue
            if target_id_set is not None and str(msg.get("id") or "") not in target_id_set:
                continue
            embeds = msg.get("embeds") or []
            if not isinstance(embeds, list):
                continue

            author_obj = msg.get("author")
            author_name = str(author_obj.get("username") or "") if isinstance(author_obj, dict) else ""
            msg_ts = str(msg.get("timestamp") or "")

            for idx, embed in enumerate(embeds):
                parsed = parse_seerr_embed(embed, message_ts=msg_ts)
                if parsed:
                    is_syncable = parsed["current_status"].strip().lower() in SYNCABLE_STATUSES
                    has_progress = bool(parsed.get("current_progress"))
                    if is_syncable or has_progress:
                        seerr_candidate_items.append({
                            "message": msg,
                            "embed_index": idx,
                            "embed": embed,
                            "card": parsed,
                        })
                    continue

                parsed_book = parse_shelfmark_embed(
                    embed,
                    message_ts=msg_ts,
                    author_name=author_name,
                )
                if parsed_book and parsed_book["current_status"].strip().lower() in SYNCABLE_STATUSES:
                    book_candidate_items.append({
                        "message": msg,
                        "embed_index": idx,
                        "embed": embed,
                        "card": parsed_book,
                    })

        total_candidates = len(seerr_candidate_items) + len(book_candidate_items)
        summary: dict[str, Any] = {
            "scanned": len(messages),
            "candidates": total_candidates,
            "updated": 0,
            "skipped": 0,
            "errors": 0,
            "changes": [],
            "tracked_states": {},
        }

        if total_candidates == 0:
            return summary

        pending_updates: list[dict[str, Any]] = []
        if seerr_candidate_items:
            pending_updates.extend(
                _resolve_seerr_candidates(
                    http_client,
                    seerr_candidate_items,
                    strip_stale_search,
                    summary,
                    discord_token=discord_token,
                    dry_run=dry_run,
                    publish_now_available=publish_now_available,
                )
            )

        if book_candidate_items:
            fetch_books = calibre_fetcher or _fetch_calibre_books
            try:
                calibre_books = fetch_books() or []
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                subprocess.SubprocessError,
                sqlite3.Error,
                json.JSONDecodeError,
            ) as exc:
                logger.warning("Calibre book lookup failed; skipping book sync: %s", exc)
                calibre_books = []

            fetch_plex = plex_audiobook_fetcher or (lambda: _fetch_plex_audiobooks(http_client))
            try:
                plex_audiobooks = fetch_plex() or []
            except (
                requests.RequestException,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
            ) as exc:
                logger.warning("Plex audiobook lookup failed; continuing without Plex: %s", exc)
                plex_audiobooks = []

            fetch_shelfmark = shelfmark_status_fetcher or (lambda: _fetch_shelfmark_status(http_client))
            try:
                raw_shelfmark_status = fetch_shelfmark()
                shelfmark_status = raw_shelfmark_status if isinstance(raw_shelfmark_status, dict) else {}
            except (
                requests.RequestException,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                json.JSONDecodeError,
            ) as exc:
                logger.warning("Shelfmark status lookup failed; continuing without Shelfmark progress: %s", exc)
                shelfmark_status = {}

            pending_updates.extend(
                _resolve_book_candidates(
                    book_candidate_items,
                    calibre_books,
                    summary,
                    plex_audiobooks=plex_audiobooks,
                    http_client=http_client,
                    discord_token=discord_token,
                    dry_run=dry_run,
                    publish_now_available=publish_now_available,
                    shelfmark_status=shelfmark_status,
                    strip_stale_search=strip_stale_search,
                )
            )

        _apply_webhook_updates(
            http_client,
            discord_token,
            channel_id,
            pending_updates,
            dry_run,
            summary,
        )

        return summary
    finally:
        if own_session and hasattr(http_client, "close"):
            http_client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Seerr webhook embed cards in #media-requests with live Seerr status."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and compute updates without editing Discord webhook messages.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Maximum number of recent Discord messages to scan (default: 100).",
    )
    parser.add_argument(
        "--channel-id",
        type=int,
        default=DEFAULT_CHANNEL_ID,
        help=f"Target Discord channel ID (default: {DEFAULT_CHANNEL_ID}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output summary as JSON.",
    )
    args = parser.parse_args(argv)

    result = sync_seerr_cards(
        channel_id=args.channel_id,
        limit=args.limit,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if args.dry_run else "LIVE"
        print(
            f"[seerr_card_sync:{mode}] scanned={result['scanned']} "
            f"candidates={result['candidates']} updated={result['updated']} "
            f"skipped={result['skipped']} errors={result['errors']}"
        )
        for ch in result["changes"]:
            print(
                f"  - {ch['title']} ({ch['media_type']}): "
                f"{ch['old_status']} -> {ch['new_status']} [msg {ch['message_id']}]"
            )

    return 0 if result["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
