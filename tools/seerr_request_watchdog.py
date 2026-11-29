#!/usr/bin/env python3
"""Seerr Stuck, Not-Found, and Unreleased Request Watchdog.

Polls Seerr (/api/v1/request?take=50&skip=0&sort=added), enriches active/failed
requests with Radarr (/api/v3/movie/{id}, /api/v3/queue) and Sonarr
(/api/v3/series/{id}, /api/v3/queue) state, classifies issues into:
  - 'failed': Seerr request status == 4
  - 'stuck': Seerr status == 1 pending > 2h, or status == 2 approved with
             media.status == 1 and no externalServiceId > 1h
  - 'not_available_yet': status == 2 linked to Radarr/Sonarr, 0 files, not in
                         queue, and unreleased/unaired
  - 'not_found': status == 2 linked to Radarr/Sonarr, > 15m old, already
                 released/aired, 0 files, and not in queue

Deduplicates alerts in /workspace/data/seerr_request_watchdog_state.json keyed by
"{request_id}:{category}". Posts user-friendly notices to #media-requests
(replying to matching Seerr webhook cards when found) and returns
(False, summary, meta) for admin-actionable failed/stuck requests so the
scheduler alerts #homelab.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
for _path in [_PROJECT_ROOT, str(Path(__file__).resolve().parent)]:
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from tools import arr_queue_watchdog
    from tools.deliver_image import get_discord_token
    from tools.nas_config import resolve_nas_config
    from tools.seerr_card_sync import (
        DISCORD_API_BASE,
        _fetch_discord_messages,
        _fetch_seerr_detail_memoized,
        get_seerr_config,
        match_card_to_request,
        parse_seerr_embed,
    )
except ImportError:
    import arr_queue_watchdog
    from deliver_image import get_discord_token
    from nas_config import resolve_nas_config
    from seerr_card_sync import (
        DISCORD_API_BASE,
        _fetch_discord_messages,
        _fetch_seerr_detail_memoized,
        get_seerr_config,
        match_card_to_request,
        parse_seerr_embed,
    )

# Preserve worktree root precedence if imported modules appended /workspace at sys.path[0].
if sys.path[0] != _PROJECT_ROOT:
    sys.path.insert(0, _PROJECT_ROOT)

logger = logging.getLogger(__name__)

PT = ZoneInfo("America/Los_Angeles")

MEDIA_REQUESTS_CHANNEL_ID = 1453427860793463000
HOMELAB_CHANNEL_ID = 1544955535722545253

RADARR_PORT = 7878
SONARR_PORT = 8989

DEFAULT_STATE_FILE = Path("/workspace/data/seerr_request_watchdog_state.json")
HTTP_TIMEOUT = 30

STUCK_PENDING_SECONDS = 7200       # 2 hours
STUCK_UNLINKED_SECONDS = 3600      # 1 hour
NOT_FOUND_MIN_AGE_SECONDS = 900    # 15 minutes
HISTORICAL_FAILED_SEED_AGE_SECONDS = 86400  # 24 hours

ADMIN_ACTIONABLE_CATEGORIES = frozenset({"failed", "stuck"})


def _parse_iso_ts(ts_str: str | None) -> float | None:
    """Parse an ISO-8601 date or datetime string into UTC epoch seconds."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    clean = ts_str.strip()
    if not clean:
        return None
    try:
        dt = datetime.fromisoformat(clean)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _format_age(seconds: float | None) -> str:
    """Format an elapsed duration in seconds into a concise human string."""
    if seconds is None or seconds < 0:
        return "unknown"
    mins = int(seconds // 60)
    if mins < 60:
        return f"{max(1, mins)}m"
    hours = seconds / 3600.0
    if hours < 48:
        return f"{hours:.1f}h"
    days = hours / 24.0
    return f"{days:.1f}d"


def _build_http_session() -> requests.Session:
    """Create a requests.Session with bounded retry and optional SSL bypass."""
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=1.5,
        status_forcelist=(429, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    if os.environ.get("SEERR_VERIFY_SSL", "").strip().lower() in ("0", "false", "no"):
        session.verify = False
    return session


def _load_state(state_file: Path) -> tuple[dict[str, Any], bool]:
    """Load deduplication state, returning (state_dict, file_existed)."""
    if not state_file.exists():
        return {"alerted": {}, "last_check_at": None}, False
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("alerted", {})
            if not isinstance(data["alerted"], dict):
                data["alerted"] = {}
            return data, True
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        logger.warning("Failed reading state file %s: %s", state_file, exc)
    return {"alerted": {}, "last_check_at": None}, True


def _save_state(state_file: Path, state: dict[str, Any]) -> None:
    """Atomically persist deduplication state to disk."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_name(
        f"{state_file.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    )
    try:
        tmp_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp_path.replace(state_file)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _get_arr_config(env_path: str | Path = "/secrets/env.json") -> tuple[str, str, str, str]:
    """Resolve (radarr_base, radarr_key, sonarr_base, sonarr_key)."""
    host_1_ip, *_ = resolve_nas_config()
    radarr_base = (os.environ.get("RADARR_BASE_URL") or f"http://{host_1_ip}:{RADARR_PORT}").strip().rstrip("/")
    sonarr_base = (os.environ.get("SONARR_BASE_URL") or f"http://{host_1_ip}:{SONARR_PORT}").strip().rstrip("/")

    sonarr_key = (os.environ.get("SONARR_API_KEY") or "").strip()
    radarr_key = (os.environ.get("RADARR_API_KEY") or "").strip()

    secrets_file = Path(env_path)
    if (not sonarr_key or not radarr_key) and secrets_file.exists():
        try:
            data = json.loads(secrets_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not sonarr_key and data.get("SONARR_API_KEY"):
                    sonarr_key = str(data["SONARR_API_KEY"]).strip()
                if not radarr_key and data.get("RADARR_API_KEY"):
                    radarr_key = str(data["RADARR_API_KEY"]).strip()
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed reading %s for Arr keys: %s", secrets_file, exc)

    if not sonarr_key or not radarr_key:
        fallback_sonarr, fallback_radarr = arr_queue_watchdog._get_api_keys()
        if not sonarr_key:
            sonarr_key = fallback_sonarr
        if not radarr_key:
            radarr_key = fallback_radarr

    return radarr_base, radarr_key, sonarr_base, sonarr_key


def _fetch_seerr_requests(
    http_client: Any,
    seerr_base_url: str,
    seerr_api_key: str,
) -> list[dict[str, Any]]:
    """Poll Seerr /api/v1/request?take=50&skip=0&sort=added."""
    resp = http_client.get(
        f"{seerr_base_url}/api/v1/request",
        headers={"X-Api-Key": seerr_api_key},
        params={"take": 50, "skip": 0, "sort": "added"},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(results, list):
        return []
    return [r for r in results if isinstance(r, dict)]


def _fetch_arr_queue_records(
    http_client: Any,
    base_url: str,
    api_key: str,
    app_name: str,
) -> list[dict[str, Any]]:
    """Fetch Radarr or Sonarr /api/v3/queue records safely."""
    if not api_key:
        return []
    try:
        resp = http_client.get(
            f"{base_url}/api/v3/queue",
            headers={"X-Api-Key": api_key},
            params={"pageSize": 250},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        records = payload.get("records") if isinstance(payload, dict) else payload
        if isinstance(records, list):
            return [r for r in records if isinstance(r, dict)]
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed fetching %s queue: %s", app_name, exc)
    return []


def _fetch_arr_entity_memoized(
    http_client: Any,
    base_url: str,
    api_key: str,
    endpoint_prefix: str,
    entity_id: int | str,
    cache: dict[tuple[str, str], dict[str, Any] | None],
    app_name: str,
) -> dict[str, Any] | None:
    """Fetch Radarr movie (/api/v3/movie/{id}) or Sonarr series (/api/v3/series/{id}) memoized."""
    if not api_key:
        return None
    key = (endpoint_prefix, str(entity_id))
    if key in cache:
        return cache[key]
    try:
        resp = http_client.get(
            f"{base_url}/api/v3/{endpoint_prefix}/{entity_id}",
            headers={"X-Api-Key": api_key},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        cache[key] = data if isinstance(data, dict) else None
    except (requests.RequestException, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("Failed fetching %s %s/%s: %s", app_name, endpoint_prefix, entity_id, exc)
        cache[key] = None
    return cache[key]


def _normalize_media_type(req: dict[str, Any]) -> str:
    media = req.get("media") or {}
    mtype = str(media.get("mediaType") or req.get("type") or "").strip().lower()
    if mtype == "series":
        return "tv"
    return mtype


def _extract_requester(req: dict[str, Any]) -> str:
    req_by = req.get("requestedBy") or {}
    if not isinstance(req_by, dict):
        return "Unknown"
    for key in ("plexUsername", "displayName", "username", "jellyfinUsername", "email"):
        val = req_by.get(key)
        if val and str(val).strip():
            return str(val).strip()
    return "Unknown"


def _extract_title_and_year(
    req: dict[str, Any],
    detail: dict[str, Any] | None,
    arr_entity: dict[str, Any] | None,
) -> tuple[str, int | None]:
    media = req.get("media") or {}
    detail = detail or {}
    arr_entity = arr_entity or {}
    title = str(
        detail.get("title")
        or detail.get("name")
        or arr_entity.get("title")
        or media.get("title")
        or media.get("name")
        or f"Request #{req.get('id', '?')}"
    ).strip()

    year = arr_entity.get("year")
    if not isinstance(year, int):
        date_str = (
            detail.get("releaseDate")
            or detail.get("firstAirDate")
            or media.get("releaseDate")
            or media.get("firstAirDate")
            or ""
        )
        if isinstance(date_str, str) and len(date_str) >= 4 and date_str[:4].isdigit():
            year = int(date_str[:4])
        else:
            year = None

    return title, year


def _format_date_hint(raw_date: str | None) -> str | None:
    if not raw_date or not isinstance(raw_date, str):
        return None
    clean = raw_date.strip()
    if len(clean) >= 10 and clean[4] == "-" and clean[7] == "-":
        return clean[:10]
    return clean


def _has_zero_files(
    media_type: str,
    arr_entity: dict[str, Any],
    requested_seasons: set[int],
) -> bool:
    if media_type == "movie":
        return not bool(arr_entity.get("hasFile")) and int(arr_entity.get("sizeOnDisk") or 0) == 0

    seasons = arr_entity.get("seasons")
    if requested_seasons and isinstance(seasons, list):
        matched_stats = [
            (s.get("statistics") or {})
            for s in seasons
            if isinstance(s, dict) and s.get("seasonNumber") in requested_seasons
        ]
        if matched_stats:
            return all(int(st.get("episodeFileCount") or 0) == 0 for st in matched_stats)

    stats = arr_entity.get("statistics") or {}
    return int(stats.get("episodeFileCount") or 0) == 0


def _is_in_queue(
    media_type: str,
    ext_id: int,
    requested_seasons: set[int],
    radarr_queue_ids: set[int],
    sonarr_queue_items: list[tuple[int, int | None]],
) -> bool:
    if media_type == "movie":
        return ext_id in radarr_queue_ids

    for q_series_id, q_season in sonarr_queue_items:
        if q_series_id != ext_id:
            continue
        if not requested_seasons or q_season is None or q_season in requested_seasons:
            return True
    return False


def _classify_movie_release(
    movie: dict[str, Any],
    detail: dict[str, Any] | None,
    now_ts: float,
) -> tuple[str, str | None]:
    """Return ('released' | 'unreleased' | 'unknown', optional_future_date_hint)."""
    radarr_status = str(movie.get("status") or "").strip().lower()
    seerr_status = str((detail or {}).get("status") or "").strip().lower()

    digital_raw = movie.get("digitalRelease")
    physical_raw = movie.get("physicalRelease")
    cinemas_raw = movie.get("inCinemas")
    seerr_rel_raw = (detail or {}).get("releaseDate")

    digital_ts = _parse_iso_ts(digital_raw)
    physical_ts = _parse_iso_ts(physical_raw)
    cinemas_ts = _parse_iso_ts(cinemas_raw)
    seerr_rel_ts = _parse_iso_ts(seerr_rel_raw)

    future_hint = None
    for candidate_ts, candidate_raw in (
        (digital_ts, digital_raw),
        (physical_ts, physical_raw),
        (seerr_rel_ts, seerr_rel_raw),
        (cinemas_ts, cinemas_raw),
    ):
        if candidate_ts is not None and candidate_ts > now_ts:
            future_hint = _format_date_hint(candidate_raw)
            break

    if radarr_status in ("tba", "announced") or seerr_status in (
        "rumored",
        "planned",
        "in production",
        "post production",
    ):
        return "unreleased", future_hint

    if radarr_status == "incinemas":
        if (digital_ts is not None and digital_ts <= now_ts) or (
            physical_ts is not None and physical_ts <= now_ts
        ):
            return "released", None
        return "unreleased", future_hint

    if radarr_status == "released" or seerr_status == "released":
        if movie.get("isAvailable") is False and future_hint is not None:
            return "unreleased", future_hint
        return "released", None

    if movie.get("isAvailable") is False:
        return "unreleased", future_hint

    for ts in (digital_ts, physical_ts, seerr_rel_ts, cinemas_ts):
        if ts is not None:
            return ("unreleased", future_hint) if ts > now_ts else ("released", None)

    return "unknown", None


def _classify_tv_release(
    series: dict[str, Any],
    detail: dict[str, Any] | None,
    requested_seasons: set[int],
    now_ts: float,
) -> tuple[str, str | None]:
    """Return ('released' | 'unreleased' | 'unknown', optional_future_date_hint)."""
    sonarr_status = str(series.get("status") or "").strip().lower()
    seerr_status = str((detail or {}).get("status") or "").strip().lower()

    if requested_seasons:
        sonarr_season_map = {
            int(s["seasonNumber"]): s
            for s in (series.get("seasons") or [])
            if isinstance(s, dict) and s.get("seasonNumber") is not None
        }
        seerr_season_map = {
            int(s["seasonNumber"]): s
            for s in ((detail or {}).get("seasons") or [])
            if isinstance(s, dict) and s.get("seasonNumber") is not None
        }
        any_aired = False
        any_unaired = False
        future_hint: str | None = None

        for sn in sorted(requested_seasons):
            s_stat = (sonarr_season_map.get(sn) or {}).get("statistics") or {}
            prev_air_ts = _parse_iso_ts(s_stat.get("previousAiring"))
            next_air_raw = s_stat.get("nextAiring")
            next_air_ts = _parse_iso_ts(next_air_raw)
            ep_count = int(s_stat.get("episodeCount") or 0)

            seerr_air_raw = (seerr_season_map.get(sn) or {}).get("airDate")
            seerr_air_ts = _parse_iso_ts(seerr_air_raw)

            if (prev_air_ts is not None and prev_air_ts <= now_ts) or ep_count > 0:
                any_aired = True
            elif (next_air_ts is not None and next_air_ts > now_ts) or (
                seerr_air_ts is not None and seerr_air_ts > now_ts
            ):
                any_unaired = True
                if future_hint is None:
                    if next_air_ts is not None and next_air_ts > now_ts:
                        future_hint = _format_date_hint(next_air_raw)
                    elif seerr_air_ts is not None and seerr_air_ts > now_ts:
                        future_hint = _format_date_hint(seerr_air_raw)
            elif seerr_air_ts is not None and seerr_air_ts <= now_ts and sonarr_status != "upcoming":
                any_aired = True

        if any_aired:
            return "released", None
        if any_unaired or sonarr_status == "upcoming":
            return "unreleased", future_hint

    stats = series.get("statistics") or {}
    ep_count = int(stats.get("episodeCount") or 0)
    total_ep_count = int(stats.get("totalEpisodeCount") or 0)
    prev_air_ts = _parse_iso_ts(series.get("previousAiring"))
    next_air_raw = series.get("nextAiring")
    next_air_ts = _parse_iso_ts(next_air_raw)
    first_air_raw = series.get("firstAired") or (detail or {}).get("firstAirDate")
    first_air_ts = _parse_iso_ts(first_air_raw)

    future_hint = None
    for ts, raw in ((next_air_ts, next_air_raw), (first_air_ts, first_air_raw)):
        if ts is not None and ts > now_ts:
            future_hint = _format_date_hint(raw)
            break

    if sonarr_status == "upcoming" or seerr_status in ("planned", "in production"):
        return "unreleased", future_hint

    if ep_count > 0 or (prev_air_ts is not None and prev_air_ts <= now_ts):
        return "released", None

    if (next_air_ts is not None and next_air_ts > now_ts) or (
        first_air_ts is not None and first_air_ts > now_ts
    ):
        return "unreleased", future_hint

    if ep_count == 0 and total_ep_count > 0 and prev_air_ts is None:
        return "unreleased", future_hint

    if first_air_ts is not None and first_air_ts <= now_ts:
        return "released", None

    return "unknown", None


def classify_request(
    req: dict[str, Any],
    detail: dict[str, Any] | None = None,
    arr_entity: dict[str, Any] | None = None,
    in_queue: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Classify a single Seerr request into failed, stuck, not_available_yet, not_found, or None."""
    if now_ts is None:
        now_ts = time.time()

    req_id = req.get("id")
    if req_id is None:
        return None

    req_status = req.get("status")
    media = req.get("media") or {}
    media_status = media.get("status")
    media_type = _normalize_media_type(req)
    ext_id = media.get("externalServiceId")

    # Declined (3) or Completed (5) or already Available (media.status == 5 when not failed)
    if req_status in (3, 5) or (req_status != 4 and media_status == 5):
        return None

    requested_seasons = {
        int(s["seasonNumber"])
        for s in (req.get("seasons") or [])
        if isinstance(s, dict) and s.get("seasonNumber") is not None
    }
    requester = _extract_requester(req)
    title, year = _extract_title_and_year(req, detail, arr_entity)
    title_display = f"{title} ({year})" if year else title
    service_name = "Sonarr" if media_type == "tv" else "Radarr"

    created_ts = _parse_iso_ts(req.get("createdAt"))
    updated_ts = _parse_iso_ts(req.get("updatedAt"))

    def _make_finding(
        category: str,
        age_seconds: float | None,
        reason: str,
        release_hint: str | None = None,
    ) -> dict[str, Any]:
        return {
            "request_id": int(req_id),
            "category": category,
            "media_type": media_type or "movie",
            "title": title,
            "year": year,
            "title_display": title_display,
            "requester": requester,
            "age_seconds": age_seconds,
            "reason": reason,
            "service_name": service_name,
            "release_hint": release_hint,
            "requested_seasons": sorted(requested_seasons),
        }

    # (a) failed
    if req_status == 4:
        ref_ts = updated_ts or created_ts
        age = (now_ts - ref_ts) if ref_ts is not None else None
        return _make_finding("failed", age, "Seerr request status == 4 (Failed)")

    # (b) stuck: pending approval > 2h, or approved with media.status == 1 and no externalServiceId > 1h
    if req_status == 1:
        if created_ts is not None:
            age = now_ts - created_ts
            if age > STUCK_PENDING_SECONDS:
                return _make_finding(
                    "stuck",
                    age,
                    f"Pending approval for {_format_age(age)} (> 2h)",
                )
        return None

    if req_status == 2 and media_status == 1 and not ext_id:
        ref_ts = updated_ts or created_ts
        if ref_ts is not None:
            age = now_ts - ref_ts
            if age > STUCK_UNLINKED_SECONDS:
                return _make_finding(
                    "stuck",
                    age,
                    f"Approved with media.status=1 and no externalServiceId for {_format_age(age)} (> 1h)",
                )
        return None

    # (c) & (d) require status == 2 linked to Radarr/Sonarr, 0 files, and not in queue
    if req_status != 2 or not ext_id or arr_entity is None:
        return None

    # Partially available TV with no season filter already has files
    if media_type == "tv" and media_status == 4 and not requested_seasons:
        return None

    if not _has_zero_files(media_type, arr_entity, requested_seasons):
        return None

    if in_queue:
        return None

    if media_type == "tv":
        rel_state, release_hint = _classify_tv_release(arr_entity, detail, requested_seasons, now_ts)
    else:
        rel_state, release_hint = _classify_movie_release(arr_entity, detail, now_ts)

    ref_ts = updated_ts or created_ts
    age = (now_ts - ref_ts) if ref_ts is not None else None

    if rel_state == "unreleased":
        hint_note = f" (expected {release_hint})" if release_hint else ""
        return _make_finding(
            "not_available_yet",
            age,
            f"Linked in {service_name} with 0 files, not in queue, unreleased/unaired{hint_note}",
            release_hint=release_hint,
        )

    if rel_state == "released" and age is not None and age > NOT_FOUND_MIN_AGE_SECONDS:
        return _make_finding(
            "not_found",
            age,
            f"Linked in {service_name}, released/aired, 0 files, not in queue after {_format_age(age)}",
        )

    return None


def _find_matching_card_message_id(
    target_req_id: int,
    messages: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> str | None:
    """Locate the #media-requests Seerr webhook card message ID matching target_req_id."""
    if not messages or not candidates:
        return None

    for msg in messages:
        if not isinstance(msg, dict) or not msg.get("webhook_id"):
            continue
        msg_id = msg.get("id")
        if not msg_id:
            continue
        embeds = msg.get("embeds") or []
        if not isinstance(embeds, list):
            continue
        for embed in embeds:
            card = parse_seerr_embed(embed, message_ts=str(msg.get("timestamp") or ""))
            if not card:
                continue
            matched = match_card_to_request(card, candidates)
            if isinstance(matched, dict):
                matched_req = matched.get("request") or matched
                if matched_req.get("id") == target_req_id:
                    return str(msg_id)
    return None


def _format_media_requests_notice(finding: dict[str, Any]) -> str:
    """Format a concise user-friendly notice for #media-requests."""
    cat = finding["category"]
    title = finding["title_display"]
    requester = finding["requester"]
    service = finding["service_name"]
    age_str = _format_age(finding.get("age_seconds"))

    if cat == "failed":
        return (
            f"❌ **Request Failed:** **{title}** (requested by **{requester}**) "
            f"hit an error in Seerr. An admin has been notified to look into it."
        )
    if cat == "stuck":
        if "Pending approval" in finding.get("reason", ""):
            return (
                f"⏳ **Pending Approval:** **{title}** (requested by **{requester}**) "
                f"has been waiting for approval for {age_str}. An admin has been notified."
            )
        return (
            f"⏳ **Request Stuck:** **{title}** (requested by **{requester}**) "
            f"was approved {age_str} ago but hasn't synced to {service} yet. An admin has been notified."
        )
    if cat == "not_available_yet":
        hint = finding.get("release_hint")
        hint_txt = f" (expected {hint})" if hint else ""
        return (
            f"📅 **Not Available Yet:** **{title}** (requested by **{requester}**) "
            f"hasn't been released yet{hint_txt}. It's queued in {service} and will grab automatically once out."
        )
    return (
        f"🔍 **No Releases Found Yet:** **{title}** (requested by **{requester}**) "
        f"hasn't matched any downloadable releases in {service} yet. {service} will keep monitoring for it."
    )


def _format_homelab_summary(admin_findings: list[dict[str, Any]]) -> str:
    """Format an actionable #homelab alert summary for failed/stuck Seerr requests."""
    lines = ["⚠️ **Seerr Request Watchdog Alert (Admin Action Needed)**"]
    for f in admin_findings:
        tag = f["category"].upper()
        lines.append(
            f"• [{tag}] **#{f['request_id']}** `{f['title_display']}` ({f['media_type']}) "
            f"— requester: `{f['requester']}` — {f['reason']}"
        )
    return "\n".join(lines)


def _post_discord_notice(
    http_client: Any,
    discord_token: str,
    channel_id: int | str,
    content: str,
    reply_to_message_id: str | None = None,
) -> bool:
    """Post a notice to Discord #media-requests, replying to the webhook card if found."""
    payload: dict[str, Any] = {"content": content}
    if reply_to_message_id:
        payload["message_reference"] = {
            "message_id": str(reply_to_message_id),
            "channel_id": str(channel_id),
            "fail_if_not_exists": False,
        }
    try:
        resp = http_client.post(
            f"{DISCORD_API_BASE}/channels/{channel_id}/messages",
            headers={
                "Authorization": f"Bot {discord_token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return True
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        logger.warning("Failed posting Discord notice to %s: %s", channel_id, exc)
        return False


def run_watchdog(
    force: bool = False,
    dry_run: bool = False,
    state_file: Path | str = DEFAULT_STATE_FILE,
    media_channel_id: int | str = MEDIA_REQUESTS_CHANNEL_ID,
    http_client: Any = None,
    now_ts: float | None = None,
    discord_limit: int = 100,
    env_path: str | Path = "/secrets/env.json",
) -> tuple[bool, str, dict[str, Any]]:
    """Run one Seerr request watchdog cycle and return (ok, summary, meta)."""
    if now_ts is None:
        now_ts = time.time()

    state_path = Path(state_file)
    state, state_existed = _load_state(state_path)
    alerted_map = state.setdefault("alerted", {})

    own_session = http_client is None
    if own_session:
        http_client = _build_http_session()

    try:
        seerr_base_url, seerr_api_key = get_seerr_config(env_path=env_path)
        requests_list = _fetch_seerr_requests(http_client, seerr_base_url, seerr_api_key)

        active_requests: list[dict[str, Any]] = []
        need_radarr = False
        need_sonarr = False

        for req in requests_list:
            req_status = req.get("status")
            media = req.get("media") or {}
            media_status = media.get("status")
            if req_status in (3, 5) or (req_status != 4 and media_status == 5):
                continue
            active_requests.append(req)
            if req_status == 2 and media.get("externalServiceId"):
                mtype = _normalize_media_type(req)
                if mtype == "tv":
                    need_sonarr = True
                else:
                    need_radarr = True

        radarr_base = ""
        radarr_key = ""
        sonarr_base = ""
        sonarr_key = ""
        if need_radarr or need_sonarr:
            radarr_base, radarr_key, sonarr_base, sonarr_key = _get_arr_config(env_path=env_path)

        radarr_queue_ids: set[int] = set()
        if need_radarr and radarr_key:
            for row in _fetch_arr_queue_records(http_client, radarr_base, radarr_key, "Radarr"):
                mid = row.get("movieId")
                if mid is not None:
                    try:
                        radarr_queue_ids.add(int(mid))
                    except (TypeError, ValueError):
                        pass

        sonarr_queue_items: list[tuple[int, int | None]] = []
        if need_sonarr and sonarr_key:
            for row in _fetch_arr_queue_records(http_client, sonarr_base, sonarr_key, "Sonarr"):
                sid = row.get("seriesId")
                if sid is None:
                    continue
                try:
                    sid_int = int(sid)
                except (TypeError, ValueError):
                    continue
                ep_info = row.get("episode") if isinstance(row.get("episode"), dict) else {}
                raw_sn = row.get("seasonNumber", ep_info.get("seasonNumber"))
                sn_int: int | None = None
                if raw_sn is not None:
                    try:
                        sn_int = int(raw_sn)
                    except (TypeError, ValueError):
                        sn_int = None
                sonarr_queue_items.append((sid_int, sn_int))

        seerr_detail_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        arr_entity_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        enriched_candidates: list[dict[str, Any]] = []
        findings: list[dict[str, Any]] = []
        seeded_count = 0

        for req in active_requests:
            media = req.get("media") or {}
            media_type = _normalize_media_type(req) or "movie"
            tmdb_id = media.get("tmdbId")
            detail: dict[str, Any] | None = None
            if tmdb_id is not None:
                detail = _fetch_seerr_detail_memoized(
                    http_client,
                    seerr_base_url,
                    seerr_api_key,
                    media_type,
                    tmdb_id,
                    seerr_detail_cache,
                )

            enriched_candidates.append({"request": req, "detail": detail})

            ext_id = media.get("externalServiceId")
            arr_entity: dict[str, Any] | None = None
            in_queue = False
            if req.get("status") == 2 and ext_id:
                try:
                    ext_id_int = int(ext_id)
                except (TypeError, ValueError):
                    ext_id_int = None

                if ext_id_int is not None:
                    if media_type == "tv" and sonarr_key:
                        arr_entity = _fetch_arr_entity_memoized(
                            http_client,
                            sonarr_base,
                            sonarr_key,
                            "series",
                            ext_id_int,
                            arr_entity_cache,
                            "Sonarr",
                        )
                    elif media_type != "tv" and radarr_key:
                        arr_entity = _fetch_arr_entity_memoized(
                            http_client,
                            radarr_base,
                            radarr_key,
                            "movie",
                            ext_id_int,
                            arr_entity_cache,
                            "Radarr",
                        )

                    req_seasons = {
                        int(s["seasonNumber"])
                        for s in (req.get("seasons") or [])
                        if isinstance(s, dict) and s.get("seasonNumber") is not None
                    }
                    in_queue = _is_in_queue(
                        media_type,
                        ext_id_int,
                        req_seasons,
                        radarr_queue_ids,
                        sonarr_queue_items,
                    )

            finding = classify_request(
                req,
                detail=detail,
                arr_entity=arr_entity,
                in_queue=in_queue,
                now_ts=now_ts,
            )
            if not finding:
                continue

            dedup_key = f"{finding['request_id']}:{finding['category']}"

            # Seed/ignore pre-existing historical failed requests > 24h on first run
            if (
                not state_existed
                and finding["category"] == "failed"
                and finding.get("age_seconds") is not None
                and finding["age_seconds"] > HISTORICAL_FAILED_SEED_AGE_SECONDS
            ):
                if dedup_key not in alerted_map:
                    alerted_map[dedup_key] = {
                        "request_id": finding["request_id"],
                        "category": finding["category"],
                        "title": finding["title_display"],
                        "requester": finding["requester"],
                        "alerted_at": datetime.fromtimestamp(now_ts, tz=PT).isoformat(),
                        "seeded": True,
                    }
                    seeded_count += 1
                continue

            if not force and dedup_key in alerted_map:
                continue

            findings.append(finding)

        posted_notices: list[dict[str, Any]] = []
        post_errors = 0

        if findings and not dry_run:
            discord_token = get_discord_token()
            try:
                messages = _fetch_discord_messages(http_client, discord_token, media_channel_id, discord_limit)
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                logger.warning("Failed fetching #media-requests history for reply matching: %s", exc)
                messages = []

            for f in findings:
                reply_id = _find_matching_card_message_id(
                    f["request_id"],
                    messages,
                    enriched_candidates,
                )
                notice = _format_media_requests_notice(f)
                sent = _post_discord_notice(
                    http_client,
                    discord_token,
                    media_channel_id,
                    notice,
                    reply_to_message_id=reply_id,
                )
                if sent:
                    dedup_key = f"{f['request_id']}:{f['category']}"
                    alerted_map[dedup_key] = {
                        "request_id": f["request_id"],
                        "category": f["category"],
                        "title": f["title_display"],
                        "requester": f["requester"],
                        "alerted_at": datetime.fromtimestamp(now_ts, tz=PT).isoformat(),
                        "reply_to_message_id": reply_id,
                        "seeded": False,
                    }
                    posted_notices.append({
                        **f,
                        "reply_to_message_id": reply_id,
                        "notice": notice,
                    })
                else:
                    post_errors += 1

        if not dry_run:
            state["last_check_at"] = datetime.fromtimestamp(now_ts, tz=PT).strftime("%Y-%m-%d %I:%M %p PT")
            _save_state(state_path, state)

        admin_findings = [f for f in findings if f["category"] in ADMIN_ACTIONABLE_CATEGORIES]
        info_findings = [f for f in findings if f["category"] not in ADMIN_ACTIONABLE_CATEGORIES]

        meta = {
            "scanned_requests": len(requests_list),
            "active_requests": len(active_requests),
            "findings": findings,
            "admin_findings": admin_findings,
            "info_findings": info_findings,
            "posted_notices": posted_notices,
            "seeded_historical_failed": seeded_count,
            "post_errors": post_errors,
            "dry_run": dry_run,
        }

        if admin_findings:
            summary = _format_homelab_summary(admin_findings)
            if info_findings:
                summary += f"\n*(Also posted {len(info_findings)} informational notice(s) to #media-requests.)*"
            if post_errors:
                summary += f"\n⚠️ Failed posting {post_errors} notice(s) to #media-requests."
            return False, summary, meta

        if post_errors:
            return (
                False,
                f"⚠️ Seerr request watchdog failed posting {post_errors} notice(s) to #media-requests.",
                meta,
            )

        if info_findings:
            mode_note = " (dry-run)" if dry_run else ""
            return (
                True,
                f"(nominal - posted {len(info_findings)} user notice(s) to #media-requests{mode_note})",
                meta,
            )

        seed_note = f", seeded {seeded_count} historical failed" if seeded_count else ""
        return True, f"(nominal - 0 Seerr request issues{seed_note})", meta
    finally:
        if own_session and hasattr(http_client, "close"):
            http_client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Watch Seerr requests for failed, stuck, unreleased, or not-found items."
    )
    parser.add_argument("--force", action="store_true", help="Ignore deduplication cache.")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without posting or saving state.")
    parser.add_argument("--json", action="store_true", help="Output structured JSON summary.")
    args = parser.parse_args(argv)

    ok, summary, meta = run_watchdog(force=args.force, dry_run=args.dry_run)
    if args.json:
        print(json.dumps({"ok": ok, "summary": summary, **meta}, indent=2))
    else:
        print(summary)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
