"""Intelligent #now-available Discord webhook publisher and Plex recently-added poller.

Replaces Tautulli's blind 45-minute delay by publishing Seerr-fulfilled movies and
seasons immediately upon availability, editing multi-season cards in-place as
remaining seasons finish, and polling Plex /library/recentlyAdded with a 2-minute
debounce for weekly episodes and manual library additions.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
import unicodedata
import urllib.parse
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

for _path in [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]:
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from tools.deliver_image import get_discord_token
except ImportError:
    from deliver_image import get_discord_token

NOW_AVAILABLE_CHANNEL_ID = 1210466877835313155
NOW_AVAILABLE_WEBHOOK_ID = "1210686216031445043"
DEFAULT_STATE_PATH = Path("/workspace/data/now_available_state.json")
PLEX_COLOR = 15048717
RECENT_DEBOUNCE_SECONDS = 120.0

PLEX_WEBHOOK_USERNAME = "Plex"
PLEX_AVATAR_URL = (
    "https://raw.githubusercontent.com/Tautulli/Tautulli/master/"
    "data/interfaces/default/images/logo-plex.png"
)
DISCORD_API_BASE = "https://discord.com/api/v10"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w600_and_h900_bestv2"
PT = ZoneInfo("America/Los_Angeles")
HTTP_TIMEOUT = 15

PLEX_SECTIONS = {
    "movie": "1",
    "tv": "3",
    "series": "3",
    "show": "3",
}

_TMDB_GUID_RE = re.compile(r"(?:tmdb|themoviedb)://(\d+)", re.IGNORECASE)
_TVDB_GUID_RE = re.compile(r"(?:tvdb|thetvdb)://(\d+)", re.IGNORECASE)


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


def _normalize_title(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"[^a-z0-9]+", " ", ascii_text.lower()).strip()


def _extract_year(date_str: Any) -> int | None:
    if isinstance(date_str, int) and not isinstance(date_str, bool):
        return date_str
    if isinstance(date_str, str) and len(date_str) >= 4 and date_str[:4].isdigit():
        return int(date_str[:4])
    return None


def _default_state() -> dict[str, Any]:
    return {
        "cards": {},
        "plex_recent_watermark_ts": None,
        "published_rating_keys": [],
        "published_show_seasons": [],
    }


def get_plex_config(env_path: str | Path = "/secrets/env.json") -> tuple[str, str] | None:
    """Resolve PLEX_URL/PLEX_BASE_URL and PLEX_TOKEN from env or secrets, failing soft with None."""
    base_url = (os.environ.get("PLEX_URL") or os.environ.get("PLEX_BASE_URL") or "").strip()
    token = (os.environ.get("PLEX_TOKEN") or "").strip()

    secrets_file = Path(env_path)
    if (not base_url or not token) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not base_url:
                    raw_url = data.get("PLEX_URL") or data.get("PLEX_BASE_URL")
                    if raw_url:
                        base_url = str(raw_url).strip()
                if not token and data.get("PLEX_TOKEN"):
                    token = str(data["PLEX_TOKEN"]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s for Plex config: %s", secrets_file, exc)

    if not base_url or not token:
        return None

    return base_url.rstrip("/"), token


def load_state(state_path: str | Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    """Load persisted #now-available publisher state, returning defaults if missing/corrupt."""
    p = Path(state_path)
    if not p.exists():
        return _default_state()

    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning("Failed reading state file %s: %s", p, exc)
        return _default_state()

    if not isinstance(raw, dict):
        return _default_state()

    state = _default_state()
    if isinstance(raw.get("cards"), dict):
        state["cards"] = dict(raw["cards"])

    wm = raw.get("plex_recent_watermark_ts")
    if wm is not None and not isinstance(wm, bool):
        try:
            wm_val = float(wm)
            if math.isfinite(wm_val):
                state["plex_recent_watermark_ts"] = wm_val
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("published_rating_keys"), list):
        state["published_rating_keys"] = [
            str(k) for k in raw["published_rating_keys"] if k is not None and str(k).strip()
        ]

    if isinstance(raw.get("published_show_seasons"), list):
        state["published_show_seasons"] = [
            str(entry)
            for entry in raw["published_show_seasons"]
            if entry is not None and str(entry).strip()
        ]

    return state


def save_state(state: dict[str, Any], state_path: str | Path = DEFAULT_STATE_PATH) -> None:
    """Persist #now-available publisher state atomically via temp file + os.replace."""
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = p.with_name(f".{p.name}.tmp.{os.getpid()}.{time.time_ns()}")
    try:
        tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, p)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _compact_int_ranges(numbers: Iterable[int], item_prefix: str = "") -> list[str]:
    unique_sorted = sorted({int(n) for n in numbers})
    if not unique_sorted:
        return []

    parts: list[str] = []
    start = unique_sorted[0]
    end = unique_sorted[0]
    for num in unique_sorted[1:]:
        if num == end + 1:
            end = num
        else:
            parts.append(
                f"{item_prefix}{start}"
                if start == end
                else f"{item_prefix}{start}-{item_prefix}{end}"
            )
            start = num
            end = num
    parts.append(
        f"{item_prefix}{start}"
        if start == end
        else f"{item_prefix}{start}-{item_prefix}{end}"
    )
    return parts


def format_season_range(seasons: Iterable[int]) -> str:
    """Format season numbers compactly: [1]->'Season 1', [1,2,3]->'Seasons 1-3', [1,3,4]->'Seasons 1, 3-4'."""
    unique_sorted = sorted({int(s) for s in seasons})
    if not unique_sorted:
        return ""
    ranges = _compact_int_ranges(unique_sorted)
    label = "Season" if len(unique_sorted) == 1 else "Seasons"
    return f"{label} {', '.join(ranges)}"


def _plex_headers(plex_token: str) -> dict[str, str]:
    return {
        "Accept": "application/json",
        "X-Plex-Token": plex_token,
    }


def build_plex_web_url(machine_id: str | None, rating_key: str | int | None) -> str | None:
    """Construct a Plex Web details deep link if machine_id and rating_key are present."""
    clean_mid = str(machine_id or "").strip()
    clean_rk = str(rating_key or "").strip()
    if not clean_mid or not clean_rk:
        return None
    encoded_key = urllib.parse.quote(f"/library/metadata/{clean_rk}", safe="")
    return f"https://app.plex.tv/desktop#!/server/{clean_mid}/details?key={encoded_key}"


def fetch_plex_machine_id(http_client: Any, plex_url: str, plex_token: str) -> str | None:
    """Fetch Plex server machineIdentifier via /identity, failing soft with None."""
    if http_client is None or not plex_url or not plex_token:
        return None
    try:
        resp = http_client.get(
            f"{plex_url.rstrip('/')}/identity",
            headers=_plex_headers(plex_token),
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed fetching Plex /identity: %s", exc)
        return None

    if not isinstance(payload, dict):
        return None
    container = payload.get("MediaContainer")
    if isinstance(container, dict) and container.get("machineIdentifier"):
        return str(container["machineIdentifier"]).strip() or None
    if payload.get("machineIdentifier"):
        return str(payload["machineIdentifier"]).strip() or None
    return None


def _extract_plex_external_ids(item: dict[str, Any]) -> tuple[set[str], set[str]]:
    tmdb_ids: set[str] = set()
    tvdb_ids: set[str] = set()

    guid_strs: list[str] = []
    if item.get("guid"):
        guid_strs.append(str(item["guid"]))
    for entry in item.get("Guid") or []:
        if isinstance(entry, dict) and entry.get("id"):
            guid_strs.append(str(entry["id"]))

    for g in guid_strs:
        for match in _TMDB_GUID_RE.finditer(g):
            tmdb_ids.add(match.group(1))
        for match in _TVDB_GUID_RE.finditer(g):
            tvdb_ids.add(match.group(1))

    return tmdb_ids, tvdb_ids


def find_plex_item(
    http_client: Any,
    plex_url: str,
    plex_token: str,
    media_type: str,
    tmdb_id: int | str | None = None,
    tvdb_id: int | str | None = None,
    title: str | None = None,
    year: int | None = None,
    section_id: str | None = None,
) -> dict[str, Any] | None:
    """Find a Plex library item by tmdb/tvdb Guid or normalized title+year, failing soft."""
    if http_client is None or not plex_url or not plex_token:
        return None

    sec = str(section_id).strip() if section_id else PLEX_SECTIONS.get((media_type or "").strip().lower(), "")
    if not sec:
        return None

    try:
        resp = http_client.get(
            f"{plex_url.rstrip('/')}/library/sections/{sec}/all",
            headers=_plex_headers(plex_token),
            params={"includeGuids": 1},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed querying Plex section %s: %s", sec, exc)
        return None

    container = payload.get("MediaContainer") if isinstance(payload, dict) else None
    metadata = container.get("Metadata") if isinstance(container, dict) else None
    if not isinstance(metadata, list) or not metadata:
        return None

    target_tmdb = str(tmdb_id).strip() if tmdb_id is not None else ""
    target_tvdb = str(tvdb_id).strip() if tvdb_id is not None else ""
    target_norm_title = _normalize_title(str(title or ""))
    target_year = _to_int(year)

    parsed_items: list[tuple[dict[str, Any], set[str], set[str]]] = []
    for item in metadata:
        if not isinstance(item, dict):
            continue
        item_tmdb, item_tvdb = _extract_plex_external_ids(item)
        if target_tmdb and target_tmdb in item_tmdb:
            return item
        parsed_items.append((item, item_tmdb, item_tvdb))

    if target_tvdb:
        for item, _item_tmdb, item_tvdb in parsed_items:
            if target_tvdb in item_tvdb:
                return item

    if target_norm_title:
        year_agnostic_match: dict[str, Any] | None = None
        for item, _item_tmdb, _item_tvdb in parsed_items:
            cand_titles = {
                _normalize_title(str(item.get("title") or "")),
                _normalize_title(str(item.get("originalTitle") or "")),
            }
            if target_norm_title not in cand_titles:
                continue
            item_year = _to_int(item.get("year"))
            if target_year is not None and item_year is not None:
                if item_year == target_year:
                    return item
            elif year_agnostic_match is None:
                year_agnostic_match = item
        if year_agnostic_match is not None:
            return year_agnostic_match

    return None


def build_now_available_embed(
    title: str,
    description: str | None = None,
    plex_web_url: str | None = None,
    poster_url: str | None = None,
    status_note: str | None = None,
    now_pt: datetime | None = None,
) -> dict[str, Any]:
    """Build a Tautulli-style Plex #now-available Discord embed with PT footer."""
    embed: dict[str, Any] = {
        "title": str(title or "").strip(),
        "color": PLEX_COLOR,
    }

    clean_desc = str(description or "").strip()
    if clean_desc:
        if len(clean_desc) > 400:
            clean_desc = clean_desc[:397].rstrip() + "..."
        embed["description"] = clean_desc

    clean_poster = str(poster_url or "").strip()
    if clean_poster:
        embed["thumbnail"] = {"url": clean_poster}

    fields: list[dict[str, Any]] = []
    clean_status = str(status_note or "").strip()
    if clean_status:
        fields.append({"name": "Status", "value": clean_status, "inline": False})

    clean_url = str(plex_web_url or "").strip()
    if clean_url:
        fields.append({"name": "View Details", "value": f"[Plex Web]({clean_url})", "inline": True})

    if fields:
        embed["fields"] = fields

    if now_pt is None:
        dt_pt = datetime.now(PT)
    elif now_pt.tzinfo is None:
        dt_pt = now_pt.replace(tzinfo=PT)
    else:
        dt_pt = now_pt.astimezone(PT)

    pt_str = dt_pt.strftime("%Y-%m-%d %I:%M %p PT")
    embed["footer"] = {"text": f"Now Available on Plex • {pt_str}"}
    return embed


def _resolve_discord_token_soft(discord_token: str | None) -> str | None:
    if discord_token and str(discord_token).strip():
        return str(discord_token).strip()
    try:
        return get_discord_token()
    except (RuntimeError, OSError) as exc:
        logger.warning("Discord bot token unavailable: %s", exc)
        return None


def _resolve_webhook_token(
    http_client: Any,
    discord_token: str | None,
    channel_id: int | str,
    webhook_id: str,
) -> str | None:
    token = _resolve_discord_token_soft(discord_token)
    if not token or http_client is None:
        return None
    try:
        resp = http_client.get(
            f"{DISCORD_API_BASE}/channels/{channel_id}/webhooks",
            headers={"Authorization": f"Bot {token}"},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        webhooks = resp.json()
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed fetching webhooks for channel %s: %s", channel_id, exc)
        return None

    if not isinstance(webhooks, list):
        return None
    target_id = str(webhook_id)
    for wh in webhooks:
        if isinstance(wh, dict) and str(wh.get("id") or "") == target_id and wh.get("token"):
            return str(wh["token"])
    logger.warning("Webhook %s not found in channel %s", webhook_id, channel_id)
    return None


def _post_webhook_message(
    http_client: Any,
    webhook_id: str,
    webhook_token: str,
    embed: dict[str, Any],
) -> str | None:
    try:
        resp = http_client.post(
            f"{DISCORD_API_BASE}/webhooks/{webhook_id}/{webhook_token}",
            params={"wait": "true"},
            headers={"Content-Type": "application/json"},
            json={
                "username": PLEX_WEBHOOK_USERNAME,
                "avatar_url": PLEX_AVATAR_URL,
                "embeds": [embed],
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("id"):
            return str(payload["id"])
        return None
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed posting #now-available webhook message: %s", exc)
        return None


def _patch_webhook_message(
    http_client: Any,
    webhook_id: str,
    webhook_token: str,
    message_id: str,
    embed: dict[str, Any],
) -> tuple[bool, str]:
    try:
        resp = http_client.patch(
            f"{DISCORD_API_BASE}/webhooks/{webhook_id}/{webhook_token}/messages/{message_id}",
            headers={"Content-Type": "application/json"},
            json={"embeds": [embed]},
            timeout=HTTP_TIMEOUT,
        )
        if getattr(resp, "status_code", None) == 404:
            logger.warning("Webhook message %s returned 404 (deleted card)", message_id)
            return False, "webhook_message_404"
        resp.raise_for_status()
        return True, "ok"
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        if "404" in str(exc):
            logger.warning("Webhook message %s returned 404 (deleted card)", message_id)
            return False, "webhook_message_404"
        logger.warning("Failed patching #now-available webhook message %s: %s", message_id, exc)
        return False, "webhook_patch_failed"


def _build_tmdb_poster_url(poster_raw: Any) -> str | None:
    clean = str(poster_raw or "").strip()
    if not clean:
        return None
    if clean.startswith(("http://", "https://")):
        return clean
    return f"{TMDB_IMAGE_BASE}/{clean.lstrip('/')}"


def _add_published_rating_key(state: dict[str, Any], rating_key: str | int | None) -> None:
    clean = str(rating_key or "").strip()
    if not clean:
        return
    keys = state.setdefault("published_rating_keys", [])
    if clean not in keys:
        keys.append(clean)


def _add_published_show_season(
    state: dict[str, Any],
    show_rating_key: str | int | None,
    season_num: int | None,
) -> None:
    clean_rk = str(show_rating_key or "").strip()
    if not clean_rk or season_num is None:
        return
    pair_key = f"{clean_rk}:{int(season_num)}"
    pairs = state.setdefault("published_show_seasons", [])
    if pair_key not in pairs:
        pairs.append(pair_key)


def _match_sonarr_series(
    sonarr_series: list[dict[str, Any]] | dict[str, Any] | None,
    tmdb_id: int | None,
    tvdb_id: int | None,
) -> dict[str, Any] | None:
    if isinstance(sonarr_series, dict):
        return sonarr_series
    if not isinstance(sonarr_series, list):
        return None
    if tvdb_id is not None:
        for s in sonarr_series:
            if isinstance(s, dict) and _to_int(s.get("tvdbId")) == tvdb_id:
                return s
    if tmdb_id is not None:
        for s in sonarr_series:
            if isinstance(s, dict) and _to_int(s.get("tmdbId")) == tmdb_id:
                return s
    return None


def _compute_ready_seasons(
    req: dict[str, Any],
    detail: dict[str, Any] | None,
    req_seasons: set[int],
    sonarr_series: list[dict[str, Any]] | dict[str, Any] | None,
    tmdb_id: int | None,
    tvdb_id: int | None,
) -> list[int]:
    media = req.get("media") or {}
    detail_media_info = (detail or {}).get("mediaInfo") or {}
    req_status = _to_int(req.get("status"))
    media_status = _to_int(media.get("status")) or _to_int(detail_media_info.get("status"))

    if req_status == 5 or media_status == 5:
        return sorted(req_seasons)

    seerr_season_status: dict[int, int] = {}
    for entry in req.get("seasons") or []:
        if isinstance(entry, dict):
            sn = _to_int(entry.get("seasonNumber"))
            st = _to_int(entry.get("status"))
            if sn is not None and st is not None:
                seerr_season_status[sn] = st

    for entry in detail_media_info.get("seasons") or []:
        if isinstance(entry, dict):
            sn = _to_int(entry.get("seasonNumber"))
            st = _to_int(entry.get("status"))
            if sn is not None and st is not None and (sn not in seerr_season_status or st == 5):
                seerr_season_status[sn] = st

    ready: set[int] = {
        sn for sn in req_seasons if seerr_season_status.get(sn) == 5
    }

    matched_series = _match_sonarr_series(sonarr_series, tmdb_id=tmdb_id, tvdb_id=tvdb_id)
    if matched_series:
        series_seasons = [
            s for s in (matched_series.get("seasons") or []) if isinstance(s, dict)
        ]
        sonarr_nums = {
            _to_int(s.get("seasonNumber"))
            for s in series_seasons
            if _to_int(s.get("seasonNumber")) is not None
        }
        # Guard against TMDB-vs-TVDB season mismatch: if zero overlap, skip Sonarr season mapping.
        has_overlap = not req_seasons or bool(sonarr_nums & req_seasons)
        if has_overlap:
            for s_entry in series_seasons:
                sn = _to_int(s_entry.get("seasonNumber"))
                if sn is None or (req_seasons and sn not in req_seasons):
                    continue
                stats = s_entry.get("statistics") or {}
                file_count = max(0, _to_int(stats.get("episodeFileCount")) or 0)
                ep_count = _to_int(stats.get("episodeCount"))
                total_ep_count = _to_int(stats.get("totalEpisodeCount"))
                denom = ep_count if (ep_count is not None and ep_count > 0) else (total_ep_count or 0)
                if denom > 0 and file_count >= denom:
                    ready.add(sn)

    return sorted(ready)


def _persist_state_soft(state: dict[str, Any], state_path: str | Path) -> bool:
    try:
        save_state(state, state_path)
        return True
    except OSError as exc:
        logger.warning("Failed saving #now-available state to %s: %s", state_path, exc)
        return False


def publish_seerr_availability(
    http_client: Any,
    discord_token: str | None,
    req: dict[str, Any],
    detail: dict[str, Any] | None = None,
    requested_seasons: set[int] | list[int] | None = None,
    sonarr_series: list[dict[str, Any]] | dict[str, Any] | None = None,
    state_path: str | Path = DEFAULT_STATE_PATH,
    channel_id: int | str = NOW_AVAILABLE_CHANNEL_ID,
    webhook_id: str = NOW_AVAILABLE_WEBHOOK_ID,
    dry_run: bool = False,
    plex_config: tuple[str, str] | None = None,
    now_pt: datetime | None = None,
) -> dict[str, Any]:
    """Publish or update a #now-available card when a Seerr request becomes ready in Plex."""
    if not isinstance(req, dict):
        return {"action": "noop", "reason": "invalid_request"}

    detail_dict = detail if isinstance(detail, dict) else {}
    media = req.get("media") if isinstance(req.get("media"), dict) else {}
    detail_media_info = (
        detail_dict.get("mediaInfo") if isinstance(detail_dict.get("mediaInfo"), dict) else {}
    )

    media_type = str(media.get("mediaType") or req.get("type") or "").strip().lower()
    if media_type == "series":
        media_type = "tv"
    if media_type not in ("movie", "tv"):
        return {"action": "noop", "reason": "unsupported_media_type"}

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
    if tmdb_id is None and tvdb_id is None:
        return {"action": "noop", "reason": "missing_media_id"}

    media_key = f"{media_type}:{tmdb_id}" if tmdb_id is not None else f"{media_type}:tvdb:{tvdb_id}"

    title = str(
        detail_dict.get("title")
        or detail_dict.get("name")
        or media.get("title")
        or media.get("name")
        or ""
    ).strip()
    year = _extract_year(
        detail_dict.get("releaseDate")
        or detail_dict.get("firstAirDate")
        or media.get("releaseDate")
        or media.get("firstAirDate")
    )
    display_title = f"{title} ({year})" if (title and year) else (title or media_key)
    description = str(detail_dict.get("overview") or media.get("overview") or "").strip()
    poster_url = _build_tmdb_poster_url(
        detail_dict.get("posterPath") or media.get("posterPath")
    )

    state = load_state(state_path)
    cards = state.setdefault("cards", {})
    existing_entry = cards.get(media_key) if isinstance(cards.get(media_key), dict) else None
    resolved_plex = plex_config if plex_config is not None else get_plex_config()

    if media_type == "movie":
        req_status = _to_int(req.get("status"))
        media_status = _to_int(media.get("status")) or _to_int(detail_media_info.get("status"))
        if req_status != 5 and media_status != 5:
            return {"action": "noop", "reason": "not_available", "media_key": media_key}

        if existing_entry and existing_entry.get("message_id"):
            return {
                "action": "noop",
                "reason": "already_published",
                "media_key": media_key,
                "message_id": existing_entry.get("message_id"),
            }

        rating_key: str | None = None
        machine_id: str | None = None
        if resolved_plex and http_client is not None:
            plex_url, plex_token = resolved_plex
            plex_item = find_plex_item(
                http_client,
                plex_url,
                plex_token,
                "movie",
                tmdb_id=tmdb_id,
                tvdb_id=tvdb_id,
                title=title,
                year=year,
            )
            if plex_item and plex_item.get("ratingKey"):
                rating_key = str(plex_item["ratingKey"])
                machine_id = fetch_plex_machine_id(http_client, plex_url, plex_token)
                if not description and plex_item.get("summary"):
                    description = str(plex_item["summary"]).strip()

        plex_web_url = build_plex_web_url(machine_id, rating_key)
        embed = build_now_available_embed(
            title=display_title,
            description=description,
            plex_web_url=plex_web_url,
            poster_url=poster_url,
            status_note=None,
            now_pt=now_pt,
        )

        if dry_run:
            return {
                "action": "would_post",
                "media_key": media_key,
                "rating_key": rating_key,
                "embed": embed,
            }

        wh_token = _resolve_webhook_token(http_client, discord_token, channel_id, webhook_id)
        if not wh_token:
            return {"action": "error", "reason": "webhook_token_unavailable", "media_key": media_key}

        msg_id = _post_webhook_message(http_client, webhook_id, wh_token, embed)
        if not msg_id:
            return {"action": "error", "reason": "webhook_post_failed", "media_key": media_key}

        cards[media_key] = {
            "media_type": "movie",
            "tmdb_id": tmdb_id,
            "title": title,
            "year": year,
            "message_id": msg_id,
            "rating_key": rating_key,
            "completed": True,
        }
        _add_published_rating_key(state, rating_key)
        _persist_state_soft(state, state_path)
        return {
            "action": "posted",
            "media_key": media_key,
            "message_id": msg_id,
            "rating_key": rating_key,
        }

    # TV show flow
    req_seasons: set[int] = set()
    if requested_seasons:
        req_seasons = {
            int(s) for s in requested_seasons if _to_int(s) is not None
        }
    if not req_seasons:
        req_seasons = {
            int(s["seasonNumber"])
            for s in (req.get("seasons") or [])
            if isinstance(s, dict) and _to_int(s.get("seasonNumber")) is not None
        }
    if not req_seasons:
        raw_detail_seasons = (
            detail_media_info.get("seasons") or detail_dict.get("seasons") or []
        )
        non_specials = {
            int(s["seasonNumber"])
            for s in raw_detail_seasons
            if isinstance(s, dict)
            and _to_int(s.get("seasonNumber")) is not None
            and int(s["seasonNumber"]) > 0
        }
        req_seasons = non_specials

    ready_seasons = _compute_ready_seasons(
        req=req,
        detail=detail_dict,
        req_seasons=req_seasons,
        sonarr_series=sonarr_series,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
    )

    req_status = _to_int(req.get("status"))
    media_status = _to_int(media.get("status")) or _to_int(detail_media_info.get("status"))
    if not ready_seasons and req_status != 5 and media_status != 5:
        return {"action": "noop", "reason": "no_seasons_ready", "media_key": media_key}

    all_ready = bool(req_seasons) and set(ready_seasons) >= req_seasons
    if existing_entry is None and len(req_seasons) > 1:
        earliest_season = min(req_seasons)
        if earliest_season not in ready_seasons and not all_ready:
            return {
                "action": "noop",
                "reason": "waiting_for_earliest_season",
                "media_key": media_key,
                "ready_seasons": ready_seasons,
                "earliest_season": earliest_season,
            }

    remaining_seasons = sorted(req_seasons - set(ready_seasons))
    is_complete = len(remaining_seasons) == 0

    if existing_entry and existing_entry.get("message_id"):
        prev_ready = sorted(
            int(s)
            for s in (existing_entry.get("ready_seasons") or [])
            if _to_int(s) is not None
        )
        prev_completed = bool(existing_entry.get("completed"))
        if ready_seasons == prev_ready and is_complete == prev_completed:
            return {
                "action": "noop",
                "reason": "unchanged",
                "media_key": media_key,
                "message_id": existing_entry.get("message_id"),
                "ready_seasons": ready_seasons,
            }

    season_label = format_season_range(ready_seasons)
    embed_title = f"{display_title} - {season_label}" if season_label else display_title
    status_note = (
        f"⏳ Downloading {format_season_range(remaining_seasons)}"
        if remaining_seasons
        else None
    )

    rating_key = (
        str(existing_entry["rating_key"])
        if existing_entry and existing_entry.get("rating_key")
        else None
    )
    machine_id = None
    if resolved_plex and http_client is not None:
        plex_url, plex_token = resolved_plex
        plex_item = find_plex_item(
            http_client,
            plex_url,
            plex_token,
            "tv",
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            title=title,
            year=year,
        )
        if plex_item and plex_item.get("ratingKey"):
            rating_key = str(plex_item["ratingKey"])
            if not description and plex_item.get("summary"):
                description = str(plex_item["summary"]).strip()
        if rating_key:
            machine_id = fetch_plex_machine_id(http_client, plex_url, plex_token)

    plex_web_url = build_plex_web_url(machine_id, rating_key)
    embed = build_now_available_embed(
        title=embed_title,
        description=description,
        plex_web_url=plex_web_url,
        poster_url=poster_url,
        status_note=status_note,
        now_pt=now_pt,
    )

    if existing_entry and existing_entry.get("message_id"):
        msg_id = str(existing_entry["message_id"])
        if dry_run:
            return {
                "action": "would_patch",
                "media_key": media_key,
                "message_id": msg_id,
                "ready_seasons": ready_seasons,
                "embed": embed,
            }

        wh_token = _resolve_webhook_token(http_client, discord_token, channel_id, webhook_id)
        if not wh_token:
            return {"action": "error", "reason": "webhook_token_unavailable", "media_key": media_key}

        ok, patch_reason = _patch_webhook_message(http_client, webhook_id, wh_token, msg_id, embed)
        if not ok:
            return {
                "action": "error",
                "reason": patch_reason,
                "media_key": media_key,
                "message_id": msg_id,
            }

        cards[media_key] = {
            "media_type": "tv",
            "tmdb_id": tmdb_id,
            "tvdb_id": tvdb_id,
            "title": title,
            "year": year,
            "message_id": msg_id,
            "rating_key": rating_key,
            "requested_seasons": sorted(req_seasons),
            "ready_seasons": ready_seasons,
            "completed": is_complete,
        }
        for sn in ready_seasons:
            _add_published_show_season(state, rating_key, sn)
        _persist_state_soft(state, state_path)
        return {
            "action": "patched",
            "media_key": media_key,
            "message_id": msg_id,
            "ready_seasons": ready_seasons,
            "rating_key": rating_key,
        }

    if dry_run:
        return {
            "action": "would_post",
            "media_key": media_key,
            "ready_seasons": ready_seasons,
            "embed": embed,
        }

    wh_token = _resolve_webhook_token(http_client, discord_token, channel_id, webhook_id)
    if not wh_token:
        return {"action": "error", "reason": "webhook_token_unavailable", "media_key": media_key}

    msg_id = _post_webhook_message(http_client, webhook_id, wh_token, embed)
    if not msg_id:
        return {"action": "error", "reason": "webhook_post_failed", "media_key": media_key}

    cards[media_key] = {
        "media_type": "tv",
        "tmdb_id": tmdb_id,
        "tvdb_id": tvdb_id,
        "title": title,
        "year": year,
        "message_id": msg_id,
        "rating_key": rating_key,
        "requested_seasons": sorted(req_seasons),
        "ready_seasons": ready_seasons,
        "completed": is_complete,
    }
    for sn in ready_seasons:
        _add_published_show_season(state, rating_key, sn)
    _persist_state_soft(state, state_path)
    return {
        "action": "posted",
        "media_key": media_key,
        "message_id": msg_id,
        "ready_seasons": ready_seasons,
        "rating_key": rating_key,
    }


def _is_episode_covered_by_seerr(
    state: dict[str, Any],
    show_rk: str,
    season_num: int | None,
) -> bool:
    if not show_rk or season_num is None:
        return False

    pair_key = f"{show_rk}:{season_num}"
    if pair_key in (state.get("published_show_seasons") or []):
        return True

    for card in (state.get("cards") or {}).values():
        if not isinstance(card, dict) or card.get("media_type") != "tv":
            continue
        if str(card.get("rating_key") or "") != show_rk:
            continue
        if season_num in (card.get("ready_seasons") or []):
            return True
        if not card.get("completed") and season_num in (card.get("requested_seasons") or []):
            return True
    return False


def _format_recent_episode_group(episodes: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Return (embed_title, description, target_rating_key) for 1 or more episodes in a season."""
    ordered = sorted(
        episodes,
        key=lambda e: (_to_int(e.get("index")) or 0, str(e.get("ratingKey") or "")),
    )
    first = ordered[0]
    show_title = str(
        first.get("grandparentTitle") or first.get("parentTitle") or first.get("title") or "Unknown Show"
    ).strip()
    season_num = _to_int(first.get("parentIndex"))

    if len(ordered) == 1:
        ep_title = str(first.get("title") or "").strip()
        ep_num = _to_int(first.get("index"))
        if season_num is not None and ep_num is not None:
            if ep_title:
                embed_title = f"{show_title} - {ep_title} (S{season_num} · E{ep_num})"
            else:
                embed_title = f"{show_title} (S{season_num} · E{ep_num})"
        elif ep_title:
            embed_title = f"{show_title} - {ep_title}"
        else:
            embed_title = show_title
        description = str(first.get("summary") or "").strip()
        target_rk = str(first.get("ratingKey") or "")
        return embed_title, description, target_rk

    ep_nums = [
        int(n)
        for n in (_to_int(e.get("index")) for e in ordered)
        if n is not None
    ]
    if ep_nums:
        ep_range = ", ".join(_compact_int_ranges(ep_nums, item_prefix="E"))
    else:
        ep_range = f"{len(ordered)} Episodes"

    if season_num is not None:
        embed_title = f"{show_title} - Season {season_num} ({ep_range})"
    else:
        embed_title = f"{show_title} ({ep_range})"

    ep_lines: list[str] = []
    for ep in ordered:
        ep_num = _to_int(ep.get("index"))
        ep_title = str(ep.get("title") or "").strip()
        if ep_num is not None and ep_title:
            ep_lines.append(f"• E{ep_num}: {ep_title}")
        elif ep_title:
            ep_lines.append(f"• {ep_title}")
    description = "\n".join(ep_lines) if ep_lines else str(first.get("summary") or "").strip()
    target_rk = str(
        first.get("parentRatingKey") or first.get("grandparentRatingKey") or first.get("ratingKey") or ""
    )
    return embed_title, description, target_rk


def _public_poster_from_plex(item: dict[str, Any]) -> str | None:
    for key in ("posterUrl", "thumb"):
        val = str(item.get(key) or "").strip()
        if val.startswith(("http://", "https://")):
            return val
    return None


def _episode_group_key(item: dict[str, Any]) -> tuple[str, int | None]:
    """Return canonical (show_ident, season_num) grouping key for a Plex episode."""
    show_rk = str(item.get("grandparentRatingKey") or "").strip()
    season_num = _to_int(item.get("parentIndex"))
    show_ident = show_rk or _normalize_title(
        str(item.get("grandparentTitle") or item.get("parentTitle") or "")
    )
    return (show_ident, season_num)


def poll_plex_recently_added(
    http_client: Any = None,
    discord_token: str | None = None,
    state_path: str | Path = DEFAULT_STATE_PATH,
    channel_id: int | str = NOW_AVAILABLE_CHANNEL_ID,
    webhook_id: str = NOW_AVAILABLE_WEBHOOK_ID,
    debounce_seconds: float = RECENT_DEBOUNCE_SECONDS,
    dry_run: bool = False,
    now_ts: float | None = None,
    plex_config: tuple[str, str] | None = None,
    now_pt: datetime | None = None,
) -> dict[str, Any]:
    """Poll Plex /library/recentlyAdded with debounce, dedup, and multi-episode grouping."""
    current_ts = float(now_ts) if now_ts is not None else time.time()
    state = load_state(state_path)
    watermark = state.get("plex_recent_watermark_ts")

    if watermark is None:
        state["plex_recent_watermark_ts"] = current_ts
        if not dry_run:
            _persist_state_soft(state, state_path)
        return {
            "action": "bootstrapped",
            "watermark_ts": current_ts,
            "posted": 0,
            "skipped": 0,
            "errors": 0,
        }

    resolved_plex = plex_config if plex_config is not None else get_plex_config()
    if not resolved_plex:
        return {
            "action": "noop",
            "reason": "plex_unconfigured",
            "watermark_ts": float(watermark),
            "posted": 0,
            "skipped": 0,
            "errors": 0,
        }

    own_session = http_client is None
    if own_session:
        http_client = requests.Session()

    try:
        plex_url, plex_token = resolved_plex
        try:
            resp = http_client.get(
                f"{plex_url.rstrip('/')}/library/recentlyAdded",
                headers=_plex_headers(plex_token),
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
            logger.warning("Failed polling Plex /library/recentlyAdded: %s", exc)
            return {
                "action": "error",
                "reason": "plex_fetch_failed",
                "watermark_ts": float(watermark),
                "posted": 0,
                "skipped": 0,
                "errors": 1,
            }

        container = payload.get("MediaContainer") if isinstance(payload, dict) else None
        metadata = container.get("Metadata") if isinstance(container, dict) else None
        items = [m for m in metadata if isinstance(m, dict)] if isinstance(metadata, list) else []

        old_watermark = float(watermark)
        published_keys = set(state.get("published_rating_keys") or [])
        cards = state.get("cards") or {}

        candidate_items: list[
            tuple[dict[str, Any], float, str, str, tuple[str, int | None] | None]
        ] = []
        deferred_group_keys: set[tuple[str, int | None]] = set()
        has_undebounced = False
        min_deferred_added_at: float | None = None
        skipped = 0

        for item in items:
            added_at = _to_float(item.get("addedAt"), default=-1.0)
            if added_at <= old_watermark:
                continue

            item_type = str(item.get("type") or "").strip().lower()
            rating_key = str(item.get("ratingKey") or "").strip()

            if rating_key and rating_key in published_keys:
                skipped += 1
                continue

            if item_type == "movie":
                tmdb_ids, _tvdb_ids = _extract_plex_external_ids(item)
                if any(f"movie:{tid}" in cards for tid in tmdb_ids):
                    _add_published_rating_key(state, rating_key)
                    published_keys.add(rating_key)
                    skipped += 1
                    continue
                group_key = None
            elif item_type == "episode":
                show_rk = str(item.get("grandparentRatingKey") or "").strip()
                season_num = _to_int(item.get("parentIndex"))
                if _is_episode_covered_by_seerr(state, show_rk, season_num):
                    _add_published_rating_key(state, rating_key)
                    published_keys.add(rating_key)
                    skipped += 1
                    continue
                group_key = _episode_group_key(item)
            else:
                skipped += 1
                continue

            if (current_ts - added_at) < float(debounce_seconds):
                has_undebounced = True
                if min_deferred_added_at is None or added_at < min_deferred_added_at:
                    min_deferred_added_at = added_at
                if group_key is not None:
                    deferred_group_keys.add(group_key)
                continue

            candidate_items.append((item, added_at, item_type, rating_key, group_key))

        eligible_items: list[dict[str, Any]] = []
        max_eligible_added_at = old_watermark
        movie_posts: list[dict[str, Any]] = []
        episode_groups: dict[tuple[str, int | None], dict[str, Any]] = {}

        for item, added_at, item_type, rating_key, group_key in candidate_items:
            if group_key is not None and group_key in deferred_group_keys:
                # Hold the whole (show, season) group while any episode is still debouncing.
                has_undebounced = True
                if min_deferred_added_at is None or added_at < min_deferred_added_at:
                    min_deferred_added_at = added_at
                continue

            eligible_items.append(item)
            max_eligible_added_at = max(max_eligible_added_at, added_at)

            if item_type == "movie":
                title = str(item.get("title") or "").strip()
                year = _to_int(item.get("year"))
                display_title = f"{title} ({year})" if (title and year) else title
                movie_posts.append({
                    "title": display_title,
                    "description": str(item.get("summary") or "").strip(),
                    "poster_url": _public_poster_from_plex(item),
                    "target_rk": rating_key,
                    "rating_keys": [rating_key] if rating_key else [],
                    "added_at": added_at,
                })
            elif item_type == "episode":
                assert group_key is not None
                group = episode_groups.setdefault(
                    group_key,
                    {"episodes": [], "max_added_at": added_at, "min_added_at": added_at},
                )
                group["episodes"].append(item)
                group["max_added_at"] = max(group["max_added_at"], added_at)
                group["min_added_at"] = min(group["min_added_at"], added_at)

        pending_posts: list[dict[str, Any]] = list(movie_posts)
        for group in episode_groups.values():
            eps = group["episodes"]
            embed_title, description, target_rk = _format_recent_episode_group(eps)
            poster_url = next(
                (p for p in (_public_poster_from_plex(e) for e in eps) if p),
                None,
            )
            pending_posts.append({
                "title": embed_title,
                "description": description,
                "poster_url": poster_url,
                "target_rk": target_rk,
                "rating_keys": [
                    str(e.get("ratingKey")) for e in eps if e.get("ratingKey") is not None
                ],
                "added_at": group["min_added_at"],
            })

        pending_posts.sort(key=lambda p: p["added_at"])

        posted = 0
        errors = 0
        min_failed_added_at: float | None = None

        if pending_posts:
            machine_id = fetch_plex_machine_id(http_client, plex_url, plex_token)
            wh_token = (
                None
                if dry_run
                else _resolve_webhook_token(http_client, discord_token, channel_id, webhook_id)
            )
            if not dry_run and not wh_token:
                return {
                    "action": "error",
                    "reason": "webhook_token_unavailable",
                    "watermark_ts": old_watermark,
                    "posted": 0,
                    "skipped": skipped,
                    "errors": len(pending_posts),
                }

            for post_spec in pending_posts:
                plex_web_url = build_plex_web_url(machine_id, post_spec["target_rk"])
                embed = build_now_available_embed(
                    title=post_spec["title"],
                    description=post_spec["description"],
                    plex_web_url=plex_web_url,
                    poster_url=post_spec["poster_url"],
                    status_note=None,
                    now_pt=now_pt,
                )
                if dry_run:
                    posted += 1
                    continue

                assert wh_token is not None
                msg_id = _post_webhook_message(http_client, webhook_id, wh_token, embed)
                if msg_id:
                    posted += 1
                    for rk in post_spec["rating_keys"]:
                        _add_published_rating_key(state, rk)
                else:
                    errors += 1
                    failed_at = float(post_spec["added_at"])
                    if min_failed_added_at is None or failed_at < min_failed_added_at:
                        min_failed_added_at = failed_at

        if eligible_items:
            new_watermark = max(old_watermark, max_eligible_added_at)
        elif not has_undebounced:
            new_watermark = max(old_watermark, current_ts - float(debounce_seconds))
        else:
            new_watermark = old_watermark

        if min_deferred_added_at is not None:
            # Do not advance watermark past the earliest deferred item so held group episodes retry.
            new_watermark = max(old_watermark, min(new_watermark, min_deferred_added_at - 0.001))

        if min_failed_added_at is not None:
            # Do not advance watermark past the earliest failed item so it retries next poll.
            new_watermark = max(old_watermark, min(new_watermark, min_failed_added_at - 0.001))

        state["plex_recent_watermark_ts"] = new_watermark
        if not dry_run and (posted > 0 or skipped > 0 or new_watermark > old_watermark):
            _persist_state_soft(state, state_path)

        return {
            "action": "polled",
            "watermark_ts": new_watermark,
            "posted": posted,
            "skipped": skipped,
            "errors": errors,
            "has_undebounced": has_undebounced,
        }
    finally:
        if own_session and hasattr(http_client, "close"):
            http_client.close()
