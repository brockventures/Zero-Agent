"""Unit tests for tools/seerr_card_sync.py."""

from __future__ import annotations

import copy
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if sys.path[0] != REPO_ROOT:
    sys.path.insert(0, REPO_ROOT)

import tools.seerr_card_sync as scs

TEST_SEERR_URL = "https://198.51.100.10:5055"
TEST_SEERR_KEY = "test-seerr-api-key"
TEST_RADARR_URL = "https://198.51.100.11:7878"
TEST_RADARR_KEY = "test-radarr-api-key"
TEST_SONARR_URL = "https://198.51.100.12:8989"
TEST_SONARR_KEY = "test-sonarr-api-key"
TEST_DISCORD_TOKEN = "test-discord-bot-token"


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeHttpClient:
    """In-memory HTTP client simulating Discord v10 + Seerr v1 endpoints."""

    def __init__(
        self,
        messages: list[dict[str, Any]],
        webhooks: list[dict[str, Any]],
        seerr_pages: list[dict[str, Any]],
        details: dict[tuple[str, str], dict[str, Any]],
        patch_status: int = 200,
        arr_responses: dict[str, Any] | None = None,
    ):
        self.messages = messages
        self.webhooks = webhooks
        self.seerr_pages = seerr_pages
        self.details = details
        self.patch_status = patch_status
        self.arr_responses = arr_responses or {}
        self.get_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.patch_calls: list[tuple[str, dict[str, Any]]] = []

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 15,
    ) -> FakeResponse:
        self.get_calls.append((url, params))
        if url in self.arr_responses:
            val = self.arr_responses[url]
            if isinstance(val, Exception):
                raise val
            return FakeResponse(val)
        if url.endswith("/messages"):
            return FakeResponse(self.messages)
        if url.endswith("/webhooks"):
            return FakeResponse(self.webhooks)
        if url.endswith("/api/v1/request"):
            skip = int((params or {}).get("skip", 0))
            page_idx = skip // 100
            if page_idx < len(self.seerr_pages):
                return FakeResponse(self.seerr_pages[page_idx])
            return FakeResponse({"results": [], "pageInfo": {"pages": len(self.seerr_pages)}})
        if "/api/v1/" in url:
            tail = url.split("/api/v1/", 1)[1]
            parts = tail.split("/", 1)
            if len(parts) == 2 and (parts[0], parts[1]) in self.details:
                return FakeResponse(self.details[(parts[0], parts[1])])
            return FakeResponse({}, status_code=404)
        return FakeResponse({}, status_code=404)

    def patch(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        timeout: int = 15,
    ) -> FakeResponse:
        self.patch_calls.append((url, json or {}))
        return FakeResponse({}, status_code=self.patch_status)


def _make_embed(
    title: str,
    status: str = "Processing",
    requested_by: str = "ryan",
    seasons: str | None = None,
    poster_url: str = "https://image.tmdb.org/t/p/w600_and_h900_bestv2/abc123.jpg",
    include_readonly: bool = True,
    progress: str | None = None,
) -> dict[str, Any]:
    fields = [
        {"name": "Requested By", "value": requested_by, "inline": True},
        {"name": "Request Status", "value": status, "inline": True},
    ]
    if seasons is not None:
        fields.append({"name": "Requested Seasons", "value": seasons, "inline": True})
    if progress is not None:
        fields.append({"name": "Progress", "value": progress, "inline": False})

    embed: dict[str, Any] = {
        "title": title,
        "color": 10181046,
        "fields": fields,
        "thumbnail": {"url": poster_url},
    }
    if include_readonly:
        embed["type"] = "rich"
        embed["flags"] = 0
        embed["content_type"] = "application/json"
        embed["thumbnail"].update({
            "proxy_url": "https://media.discordapp.net/external/xyz/abc123.jpg",
            "width": 600,
            "height": 900,
            "placeholder": "aaaa",
            "placeholder_version": 1,
        })
    return embed


def test_get_seerr_config_env_and_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SEERR_BASE_URL", raising=False)
    monkeypatch.delenv("SEERR_API_KEY", raising=False)

    env_file = tmp_path / "env.json"
    env_file.write_text(
        json.dumps({
            "SEERR_BASE_URL": f"{TEST_SEERR_URL}/",
            "SEERR_API_KEY": TEST_SEERR_KEY,
        }),
        encoding="utf-8",
    )

    base_url, api_key = scs.get_seerr_config(env_file)
    assert base_url == TEST_SEERR_URL
    assert api_key == TEST_SEERR_KEY

    monkeypatch.setenv("SEERR_BASE_URL", "https://198.51.100.20:5055/")
    monkeypatch.setenv("SEERR_API_KEY", "override-key")
    base_url2, api_key2 = scs.get_seerr_config(env_file)
    assert base_url2 == "https://198.51.100.20:5055"
    assert api_key2 == "override-key"


def test_get_seerr_config_missing_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("SEERR_BASE_URL", raising=False)
    monkeypatch.delenv("SEERR_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        scs.get_seerr_config(tmp_path / "nonexistent.json")


def test_parse_seerr_embed_movie_and_tv():
    movie_embed = _make_embed(
        "Movie Request Automatically Approved: Dune: Part Two (2024)",
        status="Processing",
        requested_by="Alice",
        poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune2.jpg",
    )
    parsed_movie = scs.parse_seerr_embed(movie_embed, message_ts="2026-11-19T08:00:00Z")
    assert parsed_movie == {
        "media_type": "movie",
        "title": "Dune: Part Two",
        "year": 2024,
        "requested_by": "Alice",
        "current_status": "Processing",
        "current_progress": "",
        "requested_seasons": set(),
        "poster_path": "/dune2.jpg",
        "message_ts": "2026-11-19T08:00:00Z",
    }

    tv_embed = _make_embed(
        "Series Request Automatically Approved: The Office (US) (2005)",
        status="Partially Available",
        requested_by="Bob",
        seasons="1, 2",
        poster_url="https://image.tmdb.org/t/p/original/office_us.jpg?v=2",
        progress="✅ Searching\n⬜ Downloading",
    )
    parsed_tv = scs.parse_seerr_embed(tv_embed, message_ts="2026-11-19T08:05:00Z")
    assert parsed_tv is not None
    assert parsed_tv["media_type"] == "tv"
    assert parsed_tv["title"] == "The Office (US)"
    assert parsed_tv["year"] == 2005
    assert parsed_tv["requested_by"] == "Bob"
    assert parsed_tv["current_status"] == "Partially Available"
    assert parsed_tv["current_progress"] == "✅ Searching\n⬜ Downloading"
    assert parsed_tv["requested_seasons"] == {1, 2}
    assert parsed_tv["poster_path"] == "/office_us.jpg"


def test_parse_seerr_embed_rejects_non_seerr():
    assert scs.parse_seerr_embed({}) is None
    assert scs.parse_seerr_embed({"title": "Radarr Grabbed: Inception (2010)"}) is None
    assert scs.parse_seerr_embed(None) is None  # type: ignore[arg-type]


def test_match_card_movie_vs_tv_disambiguation():
    card_movie = {
        "media_type": "movie",
        "title": "Fargo",
        "year": 1996,
        "requested_by": "ryan",
        "requested_seasons": set(),
        "poster_path": "",
        "message_ts": "2026-11-19T08:00:00Z",
    }
    tv_cand = {
        "request": {
            "id": 10,
            "createdAt": "2026-11-19T08:00:01Z",
            "requestedBy": {"plexUsername": "ryan"},
            "media": {"mediaType": "tv", "tmdbId": 60622},
        },
        "detail": {"name": "Fargo", "firstAirDate": "2014-04-15", "posterPath": "/fargo_tv.jpg"},
    }
    movie_cand = {
        "request": {
            "id": 11,
            "createdAt": "2026-11-19T08:00:05Z",
            "requestedBy": {"plexUsername": "ryan"},
            "media": {"mediaType": "movie", "tmdbId": 275},
        },
        "detail": {"title": "Fargo", "releaseDate": "1996-03-08", "posterPath": "/fargo_movie.jpg"},
    }

    matched = scs.match_card_to_request(card_movie, [tv_cand, movie_cand])
    assert matched is movie_cand


def test_match_card_poster_path_and_timestamp_proximity():
    # Two TV requests for same poster & user (different timestamps / seasons)
    card = {
        "media_type": "tv",
        "title": "Severance",
        "year": 2022,
        "requested_by": "ryan",
        "requested_seasons": {2},
        "poster_path": "/sev.jpg",
        "message_ts": "2026-11-19T10:00:00Z",
    }
    old_req = {
        "request": {
            "id": 101,
            "createdAt": "2026-10-01T10:00:00Z",
            "requestedBy": {"displayName": "ryan"},
            "seasons": [{"seasonNumber": 1, "status": 5}],
            "media": {"mediaType": "tv", "tmdbId": 95396},
        },
        "detail": {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
    }
    new_req = {
        "request": {
            "id": 102,
            "createdAt": "2026-11-19T09:59:58Z",
            "requestedBy": {"displayName": "ryan"},
            "seasons": [{"seasonNumber": 2, "status": 2}],
            "media": {"mediaType": "tv", "tmdbId": 95396},
        },
        "detail": {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
    }
    other_user_req = {
        "request": {
            "id": 103,
            "createdAt": "2026-11-19T10:00:00Z",
            "requestedBy": {"displayName": "guest"},
            "seasons": [{"seasonNumber": 2, "status": 3}],
            "media": {"mediaType": "tv", "tmdbId": 95396},
        },
        "detail": {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
    }

    matched = scs.match_card_to_request(card, [other_user_req, old_req, new_req])
    assert matched is new_req

    # Title fallback with timestamp proximity when poster_path is absent
    card_no_poster = dict(card, poster_path="", requested_seasons=set())
    matched_prox = scs.match_card_to_request(card_no_poster, [old_req, new_req])
    assert matched_prox is new_req


def test_resolve_seerr_request_status_variants():
    assert scs.resolve_seerr_request_status({"status": 3}) == ("Declined", 15158332, "Declined")
    assert scs.resolve_seerr_request_status({"status": 4}) == ("Failed", 15158332, "Failed")
    assert scs.resolve_seerr_request_status({"status": 1, "media": {"status": 2}}) == (
        "Pending Approval",
        10181046,
        "Pending Approval",
    )
    assert scs.resolve_seerr_request_status({"status": 2, "media": {"status": 3}}) == (
        "Processing",
        10181046,
        "Processing",
    )
    assert scs.resolve_seerr_request_status({"status": 5, "media": {"status": 3}}) == (
        "Available",
        3066993,
        "Available on Plex",
    )
    assert scs.resolve_seerr_request_status({"status": 2, "media": {"status": 5}}) == (
        "Available",
        3066993,
        "Available on Plex",
    )
    assert scs.resolve_seerr_request_status({"status": 2, "media": {"status": 4}}) == (
        "Partially Available",
        15965202,
        "Partially Available on Plex",
    )


def test_resolve_seerr_request_status_tv_per_season():
    # Some seasons 4/5 -> Partially Available
    req_partial = {
        "status": 2,
        "media": {"status": 4},
        "seasons": [
            {"seasonNumber": 1, "status": 2},
            {"seasonNumber": 2, "status": 2},
        ],
    }
    detail_partial = {
        "mediaInfo": {
            "seasons": [
                {"seasonNumber": 1, "status": 5},
                {"seasonNumber": 2, "status": 3},
            ]
        }
    }
    assert scs.resolve_seerr_request_status(
        req_partial, detail=detail_partial, requested_seasons={1, 2}
    ) == ("Partially Available", 15965202, "Partially Available on Plex")

    # All requested seasons == 5 -> Available (even if req.status is still 2)
    detail_full = {
        "mediaInfo": {
            "seasons": [
                {"seasonNumber": 1, "status": 5},
                {"seasonNumber": 2, "status": 5},
            ]
        }
    }
    assert scs.resolve_seerr_request_status(
        req_partial, detail=detail_full, requested_seasons={1, 2}
    ) == ("Available", 3066993, "Available on Plex")

    # Unrequested season 1 already available (media.status == 4), requested season 2 still processing
    req_s2_only = {
        "status": 2,
        "media": {"status": 4},
        "seasons": [{"seasonNumber": 2, "status": 2}],
    }
    detail_s1_avail = {
        "mediaInfo": {
            "seasons": [
                {"seasonNumber": 1, "status": 5},
                {"seasonNumber": 2, "status": 3},
            ]
        }
    }
    assert scs.resolve_seerr_request_status(
        req_s2_only, detail=detail_s1_avail, requested_seasons={2}
    ) == ("Processing", 10181046, "Processing")


def test_build_updated_embed_strips_readonly_and_formats_pt():
    orig = _make_embed(
        "Movie Request Automatically Approved: Arrival (2016)",
        status="Processing",
        include_readonly=True,
    )
    orig["timestamp"] = "2026-12-08T03:54:00.000Z"
    orig_snapshot = copy.deepcopy(orig)
    fixed_pt = datetime(2026, 11, 19, 14, 35, tzinfo=ZoneInfo("America/Los_Angeles"))

    updated = scs.build_updated_embed(
        orig,
        new_status="Available",
        new_color=3066993,
        footer_suffix="Available on Plex",
        now_pt=fixed_pt,
    )

    assert orig == orig_snapshot  # deep copy did not mutate input
    assert "timestamp" not in updated
    assert updated["color"] == 3066993
    status_field = next(f for f in updated["fields"] if f["name"] == "Request Status")
    assert status_field["value"] == "Available"
    assert updated["footer"]["text"] == "Status synced via Seerr • Available on Plex"

    for forbidden in scs.READONLY_EMBED_KEYS:
        assert forbidden not in updated
        assert forbidden not in updated["thumbnail"]
    assert updated["thumbnail"]["url"] == orig["thumbnail"]["url"]


def test_sync_seerr_cards_dry_run_and_live_patch(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs, "get_arr_config", lambda _svc: None)

    sleep_calls: list[float] = []
    monkeypatch.setattr(scs.time, "sleep", lambda sec: sleep_calls.append(sec))
    monkeypatch.setattr(
        scs.time,
        "time",
        lambda: datetime(2026, 11, 19, 8, 25, tzinfo=UTC).timestamp(),
    )

    initial_searching_progress = (
        "⏳ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    messages = [
        # Candidate 1: Movie Processing -> Available
        {
            "id": "msg-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
        # Candidate 2: TV Processing -> Partially Available
        {
            "id": "msg-2",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:10:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Andor (2022)",
                    status="Processing",
                    requested_by="ryan",
                    seasons="1, 2",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/andor.jpg",
                )
            ],
        },
        # Candidate 3: Unchanged (still Processing with matching progress)
        {
            "id": "msg-3",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:20:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Solaris (1972)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/solaris.jpg",
                    progress=initial_searching_progress,
                )
            ],
        },
        # Already Available -> not a candidate
        {
            "id": "msg-4",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T07:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Heat (1995)",
                    status="Available",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/heat.jpg",
                )
            ],
        },
        # Non-webhook bot message -> ignored
        {
            "id": "msg-5",
            "timestamp": "2026-11-19T07:05:00Z",
            "embeds": [{"title": "Chat message"}],
        },
    ]

    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "name": "Request", "token": "wh-secret-token"}]

    seerr_pages = [
        {
            "pageInfo": {"pages": 1},
            "results": [
                {
                    "id": 201,
                    "status": 5,
                    "createdAt": "2026-11-19T08:00:00Z",
                    "requestedBy": {"username": "ryan"},
                    "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
                },
                # Duplicate tmdbId to verify memoization of /api/v1/movie/438631
                {
                    "id": 202,
                    "status": 2,
                    "createdAt": "2026-11-18T08:00:00Z",
                    "requestedBy": {"username": "other_user"},
                    "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
                },
                {
                    "id": 203,
                    "status": 2,
                    "createdAt": "2026-11-19T08:10:00Z",
                    "requestedBy": {"username": "ryan"},
                    "seasons": [{"seasonNumber": 1, "status": 2}, {"seasonNumber": 2, "status": 2}],
                    "media": {"mediaType": "tv", "tmdbId": 83867, "status": 4},
                },
                {
                    "id": 204,
                    "status": 2,
                    "createdAt": "2026-11-19T08:20:00Z",
                    "requestedBy": {"username": "ryan"},
                    "media": {"mediaType": "movie", "tmdbId": 593, "status": 3},
                },
            ],
        }
    ]

    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
        ("tv", "83867"): {
            "name": "Andor",
            "firstAirDate": "2022-09-21",
            "posterPath": "/andor.jpg",
            "mediaInfo": {
                "seasons": [
                    {"seasonNumber": 1, "status": 5},
                    {"seasonNumber": 2, "status": 3},
                ]
            },
        },
        ("movie", "593"): {"title": "Solaris", "releaseDate": "1972-03-20", "posterPath": "/solaris.jpg"},
    }

    # 1. Dry run
    dry_client = FakeHttpClient(messages, webhooks, seerr_pages, details)
    dry_res = scs.sync_seerr_cards(dry_run=True, http_client=dry_client)
    assert dry_res["scanned"] == 5
    assert dry_res["candidates"] == 3
    assert dry_res["updated"] == 2
    assert dry_res["skipped"] == 1
    assert dry_res["errors"] == 0
    assert len(dry_res["changes"]) == 2
    assert all(c["dry_run"] is True for c in dry_res["changes"])
    assert len(dry_client.patch_calls) == 0
    assert sleep_calls == []
    # Memoized detail fetch: movie/438631 fetched once despite 2 requests
    detail_urls = [u for u, _ in dry_client.get_calls if "/api/v1/movie/438631" in u]
    assert len(detail_urls) == 1

    # 2. Live run
    live_client = FakeHttpClient(messages, webhooks, seerr_pages, details)
    live_res = scs.sync_seerr_cards(dry_run=False, http_client=live_client)
    assert live_res["scanned"] == 5
    assert live_res["candidates"] == 3
    assert live_res["updated"] == 2
    assert live_res["skipped"] == 1
    assert live_res["errors"] == 0
    assert len(live_client.patch_calls) == 2
    assert sleep_calls == [0.4, 0.4]

    patch_url_1, patch_body_1 = live_client.patch_calls[0]
    assert patch_url_1 == (
        f"https://discord.com/api/v10/webhooks/{scs.DEFAULT_WEBHOOK_ID}/wh-secret-token/messages/msg-1"
    )
    patched_embed_1 = patch_body_1["embeds"][0]
    assert patched_embed_1["color"] == 3066993
    assert "type" not in patched_embed_1
    assert "proxy_url" not in patched_embed_1["thumbnail"]
    assert patched_embed_1["footer"]["text"] == "Status synced via Seerr • Available on Plex"

    patch_url_2, patch_body_2 = live_client.patch_calls[1]
    assert patch_url_2.endswith("/messages/msg-2")
    patched_embed_2 = patch_body_2["embeds"][0]
    assert patched_embed_2["color"] == 15965202
    assert (
        patched_embed_2["footer"]["text"]
        == "Status synced via Seerr • Partially Available on Plex"
    )


def test_seerr_card_sync_transient_timeout_suppression(monkeypatch):
    """Single transient Discord read timeouts are suppressed until 3 consecutive failures."""
    import requests

    import tools.sidecars as sc

    monkeypatch.setattr(sc, "_SEERR_SYNC_TRANSIENT_STREAK", 0)
    err = requests.exceptions.ReadTimeout("HTTPSConnectionPool(host='discord.com', port=443): Read timed out. (read timeout=30)")
    monkeypatch.setattr("tools.seerr_card_sync.sync_seerr_cards", lambda **_kw: (_ for _ in ()).throw(err))

    ok1, msg1 = sc.run_seerr_card_sync()
    ok2, msg2 = sc.run_seerr_card_sync()
    ok3, msg3 = sc.run_seerr_card_sync()

    assert ok1 is True and "suppressed" in msg1
    assert ok2 is True and "suppressed" in msg2
    assert ok3 is False and "Seerr card sync failed" in msg3

    # Clean run resets the streak
    monkeypatch.setattr("tools.seerr_card_sync.sync_seerr_cards", lambda **_kw: {"updated": 0, "errors": 0, "scanned": 5})
    ok_reset, _ = sc.run_seerr_card_sync()
    assert ok_reset is True
    assert sc._SEERR_SYNC_TRANSIENT_STREAK == 0


def test_render_progress_bar_and_format_eta():
    assert scs.render_progress_bar(-0.5) == "░░░░░░░░░░"
    assert scs.render_progress_bar(0.0) == "░░░░░░░░░░"
    assert scs.render_progress_bar(0.5) == "▓▓▓▓▓░░░░░"
    assert scs.render_progress_bar(1.0) == "▓▓▓▓▓▓▓▓▓▓"
    assert scs.render_progress_bar(1.8) == "▓▓▓▓▓▓▓▓▓▓"
    assert scs.render_progress_bar(float("nan")) == "░░░░░░░░░░"
    assert scs.render_progress_bar(0.5, width=4) == "▓▓░░"

    assert scs.format_eta(None) == ""
    assert scs.format_eta("") == ""
    assert scs.format_eta("00:00:00") == ""
    assert scs.format_eta("00:00:25") == "<1m"
    assert scs.format_eta("00:04:12") == "4m"
    assert scs.format_eta("01:12:30") == "1h 12m"
    assert scs.format_eta("02:00:00") == "2h"
    assert scs.format_eta("1.02:30:00") == "1d 2h"
    assert scs.format_eta("00:04:12.1234567") == "4m"
    assert scs.format_eta("not-an-eta") == ""


def test_get_arr_config_env_file_and_fail_soft(tmp_path, monkeypatch):
    for var in ("RADARR_BASE_URL", "RADARR_API_KEY", "SONARR_BASE_URL", "SONARR_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    missing_file = tmp_path / "missing.json"
    assert scs.get_arr_config("radarr", missing_file) is None
    assert scs.get_arr_config("sonarr", missing_file) is None
    assert scs.get_arr_config("lidarr", missing_file) is None

    env_file = tmp_path / "env.json"
    env_file.write_text(
        json.dumps({
            "RADARR_BASE_URL": f"{TEST_RADARR_URL}/",
            "RADARR_API_KEY": TEST_RADARR_KEY,
        }),
        encoding="utf-8",
    )
    assert scs.get_arr_config("radarr", env_file) == (TEST_RADARR_URL, TEST_RADARR_KEY)
    assert scs.get_arr_config("sonarr", env_file) is None

    monkeypatch.setenv("SONARR_BASE_URL", f"{TEST_SONARR_URL}/")
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    assert scs.get_arr_config("sonarr", env_file) == (TEST_SONARR_URL, TEST_SONARR_KEY)


def test_movie_progress_full_lifecycle():
    req = {"id": 1, "status": 2, "media": {"mediaType": "movie", "tmdbId": 693134}}
    detail = {"id": 693134, "title": "Dune: Part Two"}

    # 0. Pending Approval
    pending = scs.compute_media_progress(
        "movie", req, detail, "Pending Approval", set(), [], [], [], []
    )
    assert pending == (
        "⬜ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    # 1. Searching (Processing, empty queue/movies)
    searching = scs.compute_media_progress(
        "movie", req, detail, "Processing", set(), [], [], [], []
    )
    assert searching == (
        "⏳ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    # 2. Downloading with bar & ETA
    queue_dl = [{
        "movieId": 10,
        "movie": {"tmdbId": 693134},
        "size": 1000,
        "sizeleft": 350,
        "timeleft": "00:04:12",
        "status": "downloading",
        "trackedDownloadState": "downloading",
    }]
    downloading = scs.compute_media_progress(
        "movie", req, detail, "Processing", set(), queue_dl, [{"id": 10, "tmdbId": 693134, "hasFile": False}], [], []
    )
    assert downloading == (
        "✅ Searching\n"
        "⏳ Downloading (4m)\n"
        "▓▓▓▓▓▓░░░░ 65%\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    # 3. Importing
    queue_imp = [{
        "movieId": 10,
        "movie": {"tmdbId": 693134},
        "size": 1000,
        "sizeleft": 0,
        "status": "completed",
        "trackedDownloadState": "importPending",
    }]
    importing = scs.compute_media_progress(
        "movie", req, detail, "Processing", set(), queue_imp, [{"id": 10, "tmdbId": 693134, "hasFile": False}], [], []
    )
    assert importing == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "⏳ Importing\n"
        "⬜ Available on Plex"
    )

    # 4. Syncing to Plex (hasFile=True in Radarr, Seerr still Processing)
    syncing = scs.compute_media_progress(
        "movie", req, detail, "Processing", set(), [], [{"id": 10, "tmdbId": 693134, "hasFile": True}], [], []
    )
    assert syncing == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "✅ Importing\n"
        "⏳ Syncing to Plex"
    )

    # 5. Available -> None, and build_updated_embed strips Progress field
    assert scs.compute_media_progress(
        "movie", req, detail, "Available", set(), [], [{"id": 10, "tmdbId": 693134, "hasFile": True}], [], []
    ) is None

    orig_with_progress = _make_embed(
        "Movie Request Automatically Approved: Dune: Part Two (2024)",
        status="Processing",
        progress=syncing,
    )
    avail_embed = scs.build_updated_embed(
        orig_with_progress,
        new_status="Available",
        new_color=scs.COLOR_AVAILABLE,
        footer_suffix="Available on Plex",
        progress_text=None,
    )
    field_names = [f["name"].lower() for f in avail_embed["fields"]]
    assert "progress" not in field_names


def test_tv_multi_episode_and_active_download_bar():
    req = {"id": 2, "status": 2, "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980}}
    detail = {"id": 95396, "name": "Severance", "mediaInfo": {"tvdbId": 371980}}
    sonarr_series = [{
        "id": 77,
        "tvdbId": 371980,
        "tmdbId": 95396,
        "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 9, "episodeCount": 9, "totalEpisodeCount": 9}},
            {"seasonNumber": 2, "statistics": {"episodeFileCount": 3, "episodeCount": 10, "totalEpisodeCount": 10}},
        ],
    }]
    sonarr_queue = [
        {
            "seriesId": 77,
            "series": {"tvdbId": 371980, "tmdbId": 95396},
            "episode": {"seasonNumber": 2, "episodeNumber": 4},
            "size": 1000,
            "sizeleft": 400,
            "timeleft": "00:03:00",
            "status": "downloading",
            "trackedDownloadState": "downloading",
        },
        {
            "seriesId": 77,
            "series": {"tvdbId": 371980, "tmdbId": 95396},
            "episode": {"seasonNumber": 2, "episodeNumber": 5},
            "size": 1000,
            "sizeleft": 600,
            "timeleft": "00:06:15",
            "status": "downloading",
            "trackedDownloadState": "downloading",
        },
        # Unrequested season 1 upgrade should be ignored when requested_seasons == {2}
        {
            "seriesId": 77,
            "series": {"tvdbId": 371980, "tmdbId": 95396},
            "episode": {"seasonNumber": 1, "episodeNumber": 1},
            "size": 5000,
            "sizeleft": 4900,
            "timeleft": "00:50:00",
            "status": "downloading",
            "trackedDownloadState": "downloading",
        },
    ]

    progress = scs.compute_media_progress(
        "tv", req, detail, "Partially Available", {2}, [], [], sonarr_queue, sonarr_series
    )
    assert progress == (
        "✅ Searching\n"
        "⏳ Downloading (6m · 2 active)\n"
        "▓▓▓▓▓░░░░░ 50%\n"
        "⬜ Importing\n"
        "⬜ Available on Plex\n"
        "Episodes: 3/10\n"
        "▓▓▓░░░░░░░ 30%"
    )
    assert "Seasons:" not in progress
    assert len(progress) <= 600


def test_tv_multi_season_bars():
    req = {"id": 3, "status": 2, "media": {"mediaType": "tv", "tmdbId": 83867, "tvdbId": 393189}}
    detail = {"id": 83867, "name": "Andor"}
    sonarr_series = [{
        "id": 88,
        "tvdbId": 393189,
        "tmdbId": 83867,
        "seasons": [
            {"seasonNumber": 0, "statistics": {"episodeFileCount": 0, "episodeCount": 2, "totalEpisodeCount": 2}},
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 12, "episodeCount": 12, "totalEpisodeCount": 12}},
            {"seasonNumber": 2, "statistics": {"episodeFileCount": 6, "episodeCount": 12, "totalEpisodeCount": 12}},
        ],
    }]

    progress = scs.compute_media_progress(
        "tv", req, detail, "Partially Available", {1, 2}, [], [], [], sonarr_series
    )
    assert progress == (
        "✅ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex\n"
        "Episodes: 18/24\n"
        "▓▓▓▓▓▓▓▓░░ 75%\n"
        "Seasons: 1/2 complete\n"
        "▓▓▓▓▓░░░░░ 50%"
    )


def test_progress_lines_mobile_compact_no_overflow():
    """Every rendered progress line stays <= 30 chars and separates bars from headers."""
    # Downloading helper with and without metadata details
    assert scs._build_downloading_line([{"size": 1000, "sizeleft": 500}], is_tv=False) == (
        "⏳ Downloading\n"
        "▓▓▓▓▓░░░░░ 50%"
    )
    assert scs._build_downloading_line(
        [
            {"size": 1000, "sizeleft": 200, "timeleft": "00:01:00"},
            {"size": 1000, "sizeleft": 800, "timeleft": "00:01:15"},
        ],
        is_tv=True,
    ) == (
        "⏳ Downloading (1m · 2 active)\n"
        "▓▓▓▓▓░░░░░ 50%"
    )

    # 1. Movie downloading
    movie_req = {"id": 10, "status": 2, "media": {"mediaType": "movie", "tmdbId": 693134}}
    movie_detail = {"id": 693134, "title": "Dune: Part Two"}
    movie_progress = scs.compute_media_progress(
        "movie",
        movie_req,
        movie_detail,
        "Processing",
        set(),
        [{"movieId": 10, "movie": {"tmdbId": 693134}, "size": 1000, "sizeleft": 250, "timeleft": "00:08:00", "status": "downloading"}],
        [{"id": 10, "tmdbId": 693134, "hasFile": False}],
        [],
        [],
    )

    # 2. Single-season TV downloading
    tv_req = {"id": 11, "status": 2, "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980}}
    tv_detail = {"id": 95396, "name": "Severance", "mediaInfo": {"tvdbId": 371980}}
    tv_series = [{
        "id": 77,
        "tvdbId": 371980,
        "tmdbId": 95396,
        "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 9, "episodeCount": 9, "totalEpisodeCount": 9}},
            {"seasonNumber": 2, "statistics": {"episodeFileCount": 4, "episodeCount": 10, "totalEpisodeCount": 10}},
        ],
    }]
    tv_queue = [
        {
            "seriesId": 77,
            "series": {"tvdbId": 371980, "tmdbId": 95396},
            "episode": {"seasonNumber": 2, "episodeNumber": 5},
            "size": 1000,
            "sizeleft": 400,
            "timeleft": "00:02:00",
            "status": "downloading",
        },
        {
            "seriesId": 77,
            "series": {"tvdbId": 371980, "tmdbId": 95396},
            "episode": {"seasonNumber": 2, "episodeNumber": 6},
            "size": 1000,
            "sizeleft": 600,
            "timeleft": "00:04:00",
            "status": "downloading",
        },
    ]
    single_season_progress = scs.compute_media_progress(
        "tv", tv_req, tv_detail, "Partially Available", {2}, [], [], tv_queue, tv_series
    )

    # 3. Multi-season TV downloading
    multi_season_progress = scs.compute_media_progress(
        "tv", tv_req, tv_detail, "Partially Available", {1, 2}, [], [], tv_queue, tv_series
    )

    for label, rendered in (
        ("movie", movie_progress),
        ("single_season_tv", single_season_progress),
        ("multi_season_tv", multi_season_progress),
    ):
        assert rendered is not None, label
        lines = rendered.splitlines()
        assert len(lines) >= 4, label
        for line in lines:
            assert len(line) <= 30, f"{label} line too long ({len(line)}): {line!r}"
            if "▓" in line or "░" in line:
                assert not any(tok in line for tok in ("Downloading", "Episodes:", "Seasons:", "active")), (
                    f"{label} overflowed bar+metadata onto single line: {line!r}"
                )


def test_sync_stale_progress_cleanup_and_diff_gating(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.delenv("SONARR_BASE_URL", raising=False)
    monkeypatch.delenv("SONARR_API_KEY", raising=False)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    unchanged_progress = (
        "✅ Searching\n"
        "⏳ Downloading (5m)\n"
        "▓▓▓▓▓░░░░░ 50%\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    messages = [
        # Already Available in Discord, but still has stale Progress field -> must be stripped
        {
            "id": "msg-stale",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Available",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                    progress="⏳ Searching\n⬜ Downloading",
                )
            ],
        },
        # Still Processing and Progress text identical -> diff-gated no-op skip
        {
            "id": "msg-noop",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:10:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Arrival (2016)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/arrival.jpg",
                    progress=unchanged_progress,
                )
            ],
        },
        # Still Processing, Progress text changed (0% -> 50%) -> PATCHed with progress_updated=True
        {
            "id": "msg-prog",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:20:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Interstellar (2014)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/interstellar.jpg",
                    progress="⏳ Searching\n⬜ Downloading\n⬜ Importing\n⬜ Available on Plex",
                )
            ],
        },
    ]

    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 301,
                "status": 5,
                "createdAt": "2026-11-19T08:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
            },
            {
                "id": 302,
                "status": 2,
                "createdAt": "2026-11-19T08:10:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 329865, "status": 3},
            },
            {
                "id": 303,
                "status": 2,
                "createdAt": "2026-11-19T08:20:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 157336, "status": 3},
            },
        ],
    }]
    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
        ("movie", "329865"): {"title": "Arrival", "releaseDate": "2016-11-11", "posterPath": "/arrival.jpg"},
        ("movie", "157336"): {"title": "Interstellar", "releaseDate": "2014-11-05", "posterPath": "/interstellar.jpg"},
    }
    arr_responses = {
        f"{TEST_RADARR_URL}/api/v3/queue": {
            "records": [
                {
                    "movieId": 1,
                    "movie": {"tmdbId": 329865},
                    "size": 1000,
                    "sizeleft": 500,
                    "timeleft": "00:05:00",
                    "status": "downloading",
                },
                {
                    "movieId": 2,
                    "movie": {"tmdbId": 157336},
                    "size": 1000,
                    "sizeleft": 500,
                    "timeleft": "00:05:00",
                    "status": "downloading",
                },
            ]
        },
        f"{TEST_RADARR_URL}/api/v3/movie": [
            {"id": 1, "tmdbId": 329865, "hasFile": False},
            {"id": 2, "tmdbId": 157336, "hasFile": False},
        ],
    }

    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=client)

    assert res["candidates"] == 3
    assert res["updated"] == 2
    assert res["skipped"] == 1
    assert res["errors"] == 0
    assert len(client.patch_calls) == 2

    # msg-stale had Progress stripped
    stale_patch_url, stale_patch_body = client.patch_calls[0]
    assert stale_patch_url.endswith("/messages/msg-stale")
    stale_fields = [f["name"].lower() for f in stale_patch_body["embeds"][0]["fields"]]
    assert "progress" not in stale_fields

    # msg-prog had Progress updated while status stayed Processing
    prog_patch_url, prog_patch_body = client.patch_calls[1]
    assert prog_patch_url.endswith("/messages/msg-prog")
    prog_field = next(f for f in prog_patch_body["embeds"][0]["fields"] if f["name"] == "Progress")
    assert prog_field["value"] == unchanged_progress
    assert prog_field["inline"] is False
    assert res["changes"][1]["progress_updated"] is True

    # Sonarr was never queried because there were no active TV candidates
    assert not any(TEST_SONARR_URL in url for url, _ in client.get_calls)


def test_sync_fail_soft_on_arr_errors_and_only_queries_needed_arr(monkeypatch):
    import requests

    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.setenv("SONARR_BASE_URL", TEST_SONARR_URL)
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)
    monkeypatch.setattr(
        scs.time,
        "time",
        lambda: datetime(2026, 11, 19, 8, 5, tzinfo=UTC).timestamp(),
    )

    messages = [
        {
            "id": "msg-tv-err",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Severance (2022)",
                    status="Processing",
                    requested_by="ryan",
                    seasons="2",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/sev.jpg",
                )
            ],
        }
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [{
            "id": 401,
            "status": 2,
            "createdAt": "2026-11-19T08:00:00Z",
            "requestedBy": {"username": "ryan"},
            "seasons": [{"seasonNumber": 2, "status": 2}],
            "media": {"mediaType": "tv", "tmdbId": 95396, "status": 3},
        }],
    }]
    details = {
        ("tv", "95396"): {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
    }
    arr_responses = {
        f"{TEST_SONARR_URL}/api/v3/queue": requests.exceptions.ConnectTimeout("sonarr down"),
        f"{TEST_SONARR_URL}/api/v3/series": RuntimeError("HTTP 502"),
    }

    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=True, http_client=client)

    assert res["errors"] == 0
    assert res["updated"] == 1
    assert res["changes"][0]["progress_updated"] is True
    # Only Sonarr queried; Radarr never queried when no active movie candidates exist
    assert any(TEST_SONARR_URL in url for url, _ in client.get_calls)
    assert not any(TEST_RADARR_URL in url for url, _ in client.get_calls)


def test_sync_seerr_cards_message_ids_filter_and_empty_short_circuit(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.delenv("SONARR_BASE_URL", raising=False)
    monkeypatch.delenv("SONARR_API_KEY", raising=False)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    messages = [
        {
            "id": "msg-old-unreleased",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-10T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Clayface (2026)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/clayface.jpg",
                )
            ],
        },
        {
            "id": "msg-new-active",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:20:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [{
            "id": 501,
            "status": 2,
            "createdAt": "2026-11-19T08:20:00Z",
            "requestedBy": {"username": "ryan"},
            "media": {"mediaType": "movie", "tmdbId": 438631, "status": 3},
        }],
    }]
    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
    }
    arr_responses = {
        f"{TEST_RADARR_URL}/api/v3/queue": {
            "records": [{
                "movieId": 1,
                "movie": {"tmdbId": 438631},
                "size": 1000,
                "sizeleft": 400,
                "timeleft": "00:02:00",
                "status": "downloading",
            }]
        },
        f"{TEST_RADARR_URL}/api/v3/movie": [{"id": 1, "tmdbId": 438631, "hasFile": False}],
    }

    # Empty message_ids short-circuits before any HTTP calls
    empty_client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    empty_res = scs.sync_seerr_cards(dry_run=False, http_client=empty_client, message_ids=set())
    assert empty_res == {
        "scanned": 0,
        "candidates": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "changes": [],
        "tracked_states": {},
    }
    assert empty_client.get_calls == []
    assert empty_client.patch_calls == []

    # Targeted message_ids filters strictly to msg-new-active and ignores msg-old-unreleased
    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=client, message_ids={"msg-new-active"})
    assert res["scanned"] == 2
    assert res["candidates"] == 1
    assert res["updated"] == 1
    assert res["tracked_states"] == {
        "msg-new-active": {
            "status": "Processing",
            "has_active_queue": True,
            "has_progress": True,
            "updated": True,
        }
    }
    assert len(client.patch_calls) == 1
    assert client.patch_calls[0][0].endswith("/messages/msg-new-active")


def test_sync_seerr_cards_tracked_states_unmatched_unchanged_and_patch_error(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.delenv("SONARR_BASE_URL", raising=False)
    monkeypatch.delenv("SONARR_API_KEY", raising=False)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    unchanged_dl = (
        "✅ Searching\n"
        "⏳ Downloading (2m)\n"
        "▓▓▓▓▓▓░░░░ 60%\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )

    messages = [
        # Unchanged active download -> skipped, must remain in tracked_states with has_active_queue=True
        {
            "id": "msg-unchanged-dl",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:10:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Arrival (2016)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/arrival.jpg",
                    progress=unchanged_dl,
                )
            ],
        },
        # Unmatched card (race condition) -> skipped, must remain in tracked_states with initial status
        {
            "id": "msg-unmatched",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:15:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Unknown Film (2026)",
                    status="Pending Approval",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/unknown.jpg",
                )
            ],
        },
        # Changed card, but PATCH returns HTTP 500 -> errors += 1, tracked_states updated=False
        {
            "id": "msg-patch-err",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-19T08:20:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Interstellar (2014)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/interstellar.jpg",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 601,
                "status": 2,
                "createdAt": "2026-11-19T08:10:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 329865, "status": 3},
            },
            {
                "id": 602,
                "status": 5,
                "createdAt": "2026-11-19T08:20:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 157336, "status": 5},
            },
        ],
    }]
    details = {
        ("movie", "329865"): {"title": "Arrival", "releaseDate": "2016-11-11", "posterPath": "/arrival.jpg"},
        ("movie", "157336"): {"title": "Interstellar", "releaseDate": "2014-11-05", "posterPath": "/interstellar.jpg"},
    }
    arr_responses = {
        f"{TEST_RADARR_URL}/api/v3/queue": {
            "records": [{
                "movieId": 1,
                "movie": {"tmdbId": 329865},
                "size": 1000,
                "sizeleft": 400,
                "timeleft": "00:02:00",
                "status": "downloading",
            }]
        },
        f"{TEST_RADARR_URL}/api/v3/movie": [{"id": 1, "tmdbId": 329865, "hasFile": False}],
    }

    client = FakeHttpClient(
        messages,
        webhooks,
        seerr_pages,
        details,
        patch_status=500,
        arr_responses=arr_responses,
    )
    res = scs.sync_seerr_cards(dry_run=False, http_client=client)

    assert res["skipped"] == 2
    assert res["errors"] == 1
    assert res["updated"] == 0
    assert res["tracked_states"] == {
        "msg-unchanged-dl": {
            "status": "Processing",
            "has_active_queue": True,
            "has_progress": True,
            "updated": False,
        },
        "msg-unmatched": {
            "status": "Pending Approval",
            "has_active_queue": False,
            "has_progress": False,
            "updated": False,
        },
        "msg-patch-err": {
            "status": "Available",
            "has_active_queue": False,
            "has_progress": False,
            "updated": False,
        },
    }

    # No candidates at all still includes tracked_states={}
    no_cand_client = FakeHttpClient([], webhooks, seerr_pages, details)
    no_cand_res = scs.sync_seerr_cards(dry_run=True, http_client=no_cand_client)
    assert no_cand_res["tracked_states"] == {}


def test_sync_stale_search_stripping_lifecycle(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.setenv("SONARR_BASE_URL", TEST_SONARR_URL)
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    now_dt = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(scs.time, "time", lambda: now_dt.timestamp())

    searching_progress = (
        "⏳ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex"
    )
    partial_tv_progress = (
        "✅ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex\n"
        "Episodes: 5/10\n"
        "▓▓▓▓▓░░░░░ 50%"
    )

    messages = [
        # 1. Fresh searching-only card (exactly 10m = 600s old) -> renders Progress block
        {
            "id": "msg-fresh-search",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T11:50:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Fresh Film (2026)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/fresh.jpg",
                )
            ],
        },
        # 2. Stale searching-only card (> 10m old, no queue) with existing Progress -> stripped
        {
            "id": "msg-stale-search",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T11:49:59Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Sleepy Film (2026)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/sleepy.jpg",
                    progress=searching_progress,
                )
            ],
        },
        # 3. Older unreleased movie already without Progress -> stays plain without PATCH
        {
            "id": "msg-unreleased-plain",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-11-10T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Clayface (2026)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/clayface.jpg",
                )
            ],
        },
        # 4. Older movie (> 10m old) WITH active Radarr download -> keeps Progress block
        {
            "id": "msg-old-active-dl",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-05T10:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
        # 5. Older TV card (> 10m old) WITH active Sonarr import -> keeps Progress block
        {
            "id": "msg-old-tv-imp",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-05T09:00:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Severance (2022)",
                    status="Processing",
                    requested_by="ryan",
                    seasons="2",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/sev.jpg",
                )
            ],
        },
        # 6. Partially Available TV card (> 10m old, no queue) -> continues showing Progress
        {
            "id": "msg-old-partial-tv",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-01T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Andor (2022)",
                    status="Partially Available",
                    requested_by="ryan",
                    seasons="1",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/andor.jpg",
                    progress=partial_tv_progress,
                )
            ],
        },
    ]

    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 701,
                "status": 2,
                "createdAt": "2026-12-06T11:50:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 1001, "status": 3},
            },
            {
                "id": 702,
                "status": 2,
                "createdAt": "2026-12-06T11:49:59Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 1002, "status": 3},
            },
            {
                "id": 703,
                "status": 2,
                "createdAt": "2026-11-10T08:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 1003, "status": 3},
            },
            {
                "id": 704,
                "status": 2,
                "createdAt": "2026-12-05T10:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 438631, "status": 3},
            },
            {
                "id": 705,
                "status": 2,
                "createdAt": "2026-12-05T09:00:00Z",
                "requestedBy": {"username": "ryan"},
                "seasons": [{"seasonNumber": 2, "status": 2}],
                "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980, "status": 3},
            },
            {
                "id": 706,
                "status": 2,
                "createdAt": "2026-12-01T08:00:00Z",
                "requestedBy": {"username": "ryan"},
                "seasons": [{"seasonNumber": 1, "status": 4}],
                "media": {"mediaType": "tv", "tmdbId": 83867, "tvdbId": 393189, "status": 4},
            },
        ],
    }]
    details = {
        ("movie", "1001"): {"title": "Fresh Film", "releaseDate": "2026-01-01", "posterPath": "/fresh.jpg"},
        ("movie", "1002"): {"title": "Sleepy Film", "releaseDate": "2026-01-01", "posterPath": "/sleepy.jpg"},
        ("movie", "1003"): {"title": "Clayface", "releaseDate": "2026-09-11", "posterPath": "/clayface.jpg"},
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
        ("tv", "95396"): {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
        ("tv", "83867"): {
            "name": "Andor",
            "firstAirDate": "2022-09-21",
            "posterPath": "/andor.jpg",
            "mediaInfo": {"seasons": [{"seasonNumber": 1, "status": 4}]},
        },
    }
    arr_responses = {
        f"{TEST_RADARR_URL}/api/v3/queue": {
            "records": [{
                "movieId": 1,
                "movie": {"tmdbId": 438631},
                "size": 1000,
                "sizeleft": 250,
                "timeleft": "00:03:00",
                "status": "downloading",
                "trackedDownloadState": "downloading",
            }]
        },
        f"{TEST_RADARR_URL}/api/v3/movie": [{"id": 1, "tmdbId": 438631, "hasFile": False}],
        f"{TEST_SONARR_URL}/api/v3/queue": {
            "records": [{
                "seriesId": 77,
                "series": {"tvdbId": 371980, "tmdbId": 95396},
                "episode": {"seasonNumber": 2, "episodeNumber": 1},
                "size": 1000,
                "sizeleft": 0,
                "status": "completed",
                "trackedDownloadState": "importing",
            }]
        },
        f"{TEST_SONARR_URL}/api/v3/series": [
            {
                "id": 77,
                "tvdbId": 371980,
                "tmdbId": 95396,
                "seasons": [
                    {"seasonNumber": 2, "statistics": {"episodeFileCount": 0, "episodeCount": 10, "totalEpisodeCount": 10}},
                ],
            },
            {
                "id": 88,
                "tvdbId": 393189,
                "tmdbId": 83867,
                "seasons": [
                    {"seasonNumber": 1, "statistics": {"episodeFileCount": 5, "episodeCount": 10, "totalEpisodeCount": 10}},
                ],
            },
        ],
    }

    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=client)

    assert res["errors"] == 0
    assert res["updated"] == 4
    assert res["skipped"] == 2
    assert res["tracked_states"] == {
        "msg-fresh-search": {
            "status": "Processing",
            "has_active_queue": False,
            "has_progress": True,
            "updated": True,
        },
        "msg-stale-search": {
            "status": "Processing",
            "has_active_queue": False,
            "has_progress": False,
            "updated": True,
        },
        "msg-unreleased-plain": {
            "status": "Processing",
            "has_active_queue": False,
            "has_progress": False,
            "updated": False,
        },
        "msg-old-active-dl": {
            "status": "Processing",
            "has_active_queue": True,
            "has_progress": True,
            "updated": True,
        },
        "msg-old-tv-imp": {
            "status": "Processing",
            "has_active_queue": True,
            "has_progress": True,
            "updated": True,
        },
        "msg-old-partial-tv": {
            "status": "Partially Available",
            "has_active_queue": False,
            "has_progress": True,
            "updated": False,
        },
    }

    patched_by_id = {url.rsplit("/", 1)[-1]: body["embeds"][0] for url, body in client.patch_calls}
    assert set(patched_by_id) == {
        "msg-fresh-search",
        "msg-stale-search",
        "msg-old-active-dl",
        "msg-old-tv-imp",
    }

    fresh_fields = {f["name"]: f["value"] for f in patched_by_id["msg-fresh-search"]["fields"]}
    assert fresh_fields["Progress"] == searching_progress

    stale_fields = {f["name"].lower(): f["value"] for f in patched_by_id["msg-stale-search"]["fields"]}
    assert "progress" not in stale_fields
    assert stale_fields["request status"] == "Processing"

    dl_fields = {f["name"]: f["value"] for f in patched_by_id["msg-old-active-dl"]["fields"]}
    assert "⏳ Downloading" in dl_fields["Progress"]

    imp_fields = {f["name"]: f["value"] for f in patched_by_id["msg-old-tv-imp"]["fields"]}
    assert "⏳ Importing" in imp_fields["Progress"]

    # When Partially Available TV becomes Available, Progress is stripped as terminal
    seerr_pages[0]["results"][5]["seasons"][0]["status"] = 5
    seerr_pages[0]["results"][5]["media"]["status"] = 5
    details[("tv", "83867")]["mediaInfo"]["seasons"][0]["status"] = 5
    avail_client = FakeHttpClient([messages[5]], webhooks, seerr_pages, details, arr_responses=arr_responses)
    avail_res = scs.sync_seerr_cards(dry_run=False, http_client=avail_client)
    assert avail_res["updated"] == 1
    assert avail_res["tracked_states"]["msg-old-partial-tv"]["has_progress"] is False
    avail_fields = {f["name"].lower() for f in avail_client.patch_calls[0][1]["embeds"][0]["fields"]}
    assert "progress" not in avail_fields


def test_sync_stale_search_disabled_or_missing_timestamp(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs, "get_arr_config", lambda _svc: None)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)
    monkeypatch.setattr(
        scs.time,
        "time",
        lambda: datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC).timestamp(),
    )

    messages = [
        # Stale timestamp, but strip_stale_search=False should keep Progress
        {
            "id": "msg-old-no-strip",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-01T00:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Solaris (1972)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/solaris.jpg",
                )
            ],
        },
        # Empty timestamp (legacy test format) -> keeps Progress even with strip_stale_search=True
        {
            "id": "msg-no-ts",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Arrival (2016)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/arrival.jpg",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 801,
                "status": 2,
                "createdAt": "2026-12-01T00:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 593, "status": 3},
            },
            {
                "id": 802,
                "status": 2,
                "createdAt": "2026-12-06T11:55:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 329865, "status": 3},
            },
        ],
    }]
    details = {
        ("movie", "593"): {"title": "Solaris", "releaseDate": "1972-03-20", "posterPath": "/solaris.jpg"},
        ("movie", "329865"): {"title": "Arrival", "releaseDate": "2016-11-11", "posterPath": "/arrival.jpg"},
    }

    # With strip_stale_search=True: old card gets no Progress (no PATCH), missing-ts card gets Progress
    default_client = FakeHttpClient(messages, webhooks, seerr_pages, details)
    default_res = scs.sync_seerr_cards(dry_run=False, http_client=default_client)
    assert default_res["updated"] == 1
    assert default_res["tracked_states"]["msg-old-no-strip"]["has_progress"] is False
    assert default_res["tracked_states"]["msg-no-ts"]["has_progress"] is True

    # With strip_stale_search=False: both cards render Progress
    keep_client = FakeHttpClient(messages, webhooks, seerr_pages, details)
    keep_res = scs.sync_seerr_cards(dry_run=False, http_client=keep_client, strip_stale_search=False)
    assert keep_res["updated"] == 2
    assert keep_res["tracked_states"]["msg-old-no-strip"]["has_progress"] is True
    assert keep_res["tracked_states"]["msg-no-ts"]["has_progress"] is True


def _make_shelfmark_embed(
    title: str = "Book Request Automatically Approved: Cage of Souls (2019)",
    author: str = "Adrian Tchaikovsky",
    requested_by: str = "iacoley",
    status: str = "Processing",
    progress: str | None = None,
) -> dict[str, Any]:
    fields = [
        {"name": "Author", "value": author, "inline": True},
        {"name": "Requested By", "value": requested_by, "inline": True},
        {"name": "Request Status", "value": status, "inline": True},
    ]
    if progress is not None:
        fields.append({"name": "Progress", "value": progress, "inline": False})
    return {
        "title": title,
        "color": scs.COLOR_PROCESSING,
        "fields": fields,
    }


def test_parse_shelfmark_embed_book_and_audiobook():
    cage_embed = _make_shelfmark_embed()
    parsed = scs.parse_shelfmark_embed(
        cage_embed,
        message_ts="2026-12-06T20:00:00Z",
        author_name="Shelfmark",
    )
    assert parsed == {
        "media_type": "book",
        "request_kind": "book",
        "title": "Cage of Souls",
        "year": 2019,
        "author": "Adrian Tchaikovsky",
        "requested_by": "iacoley",
        "current_status": "Processing",
        "current_progress": "",
        "requested_seasons": set(),
        "poster_path": "",
        "message_ts": "2026-12-06T20:00:00Z",
    }

    audio_embed = _make_shelfmark_embed(
        title="Audiobook Request Pending: Project Hail Mary",
        author="Andy Weir",
        requested_by="ryan",
        status="Pending Approval",
        progress="Queued",
    )
    parsed_audio = scs.parse_shelfmark_embed(audio_embed)
    assert parsed_audio is not None
    assert parsed_audio["media_type"] == "book"
    assert parsed_audio["request_kind"] == "audiobook"
    assert parsed_audio["title"] == "Project Hail Mary"
    assert parsed_audio["year"] is None
    assert parsed_audio["author"] == "Andy Weir"
    assert parsed_audio["current_status"] == "Pending Approval"
    assert parsed_audio["current_progress"] == "Queued"

    # Non-Shelfmark author or Seerr movie/TV title must be ignored
    assert scs.parse_shelfmark_embed(cage_embed, author_name="Seerr") is None
    assert scs.parse_shelfmark_embed(_make_embed("Movie Request Automatically Approved: Dune (2021)")) is None


def test_match_book_in_calibre_exact_subtitle_disambiguation_and_non_match():
    calibre_books = [
        {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"},
        {"title": "Project Hail Mary: A Novel", "author": "Andy Weir"},
        {"title": "The Way of Kings (Stormlight Archive, #1)", "author": "Brandon Sanderson"},
        {"title": "The Road", "author": "Jack London"},
        {"title": "The Road", "author": "Cormac McCarthy"},
        {"title": "Dune Messiah", "author": "Frank Herbert"},
        {"title": "Star Wars: Dark Force Rising", "author": "Timothy Zahn"},
    ]

    # Exact match
    exact = scs.match_book_in_calibre(
        {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"},
        calibre_books,
    )
    assert exact == {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}

    # Subtitle-stripped match (card without subtitle -> Calibre with subtitle)
    sub_match = scs.match_book_in_calibre(
        {"title": "Project Hail Mary", "author": "Andy Weir"},
        calibre_books,
    )
    assert sub_match == {"title": "Project Hail Mary: A Novel", "author": "Andy Weir"}

    # Subtitle-stripped match (card with subtitle -> Calibre with parenthetical tag)
    parenthetical_match = scs.match_book_in_calibre(
        {"title": "The Way of Kings: Book One", "author": "Brandon Sanderson"},
        calibre_books,
    )
    assert parenthetical_match == {
        "title": "The Way of Kings (Stormlight Archive, #1)",
        "author": "Brandon Sanderson",
    }

    # Author disambiguation across duplicate titles + last-name overlap
    road_match = scs.match_book_in_calibre(
        {"title": "The Road", "author": "Cormac McCarthy"},
        calibre_books,
    )
    assert road_match == {"title": "The Road", "author": "Cormac McCarthy"}

    initial_match = scs.match_book_in_calibre(
        {"title": "Cage of Souls", "author": "A. Tchaikovsky"},
        calibre_books,
    )
    assert initial_match == {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}

    # Non-matches: sequel, sibling subtitle, wrong author, missing title
    assert scs.match_book_in_calibre({"title": "Dune", "author": "Frank Herbert"}, calibre_books) is None
    assert (
        scs.match_book_in_calibre(
            {"title": "Star Wars: Heir to the Empire", "author": "Timothy Zahn"},
            calibre_books,
        )
        is None
    )
    assert (
        scs.match_book_in_calibre(
            {"title": "Cage of Souls", "author": "Different Author"},
            calibre_books,
        )
        is None
    )
    assert scs.match_book_in_calibre({"title": "Unknown Book", "author": "Anyone"}, calibre_books) is None


def test_fetch_calibre_books_ssh_and_local_sqlite_and_soft_fail(tmp_path, monkeypatch):
    captured: list[tuple[str, str, int]] = []

    def fake_ssh(host: str, cmd: str, timeout: int = 120) -> tuple[int, str, str]:
        captured.append((host, cmd, timeout))
        return (
            0,
            json.dumps([
                {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"},
                {"title": "", "author": "Ignored"},
            ]),
            "",
        )

    monkeypatch.delenv("CALIBRE_METADATA_DB_PATH", raising=False)
    monkeypatch.setattr(scs.nas_config, "HOST_1_IP", "198.51.100.82")
    monkeypatch.setattr(scs.nas_config, "run_ssh", fake_ssh)

    books = scs._fetch_calibre_books()
    assert books == [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}]
    assert len(captured) == 1
    assert captured[0][0] == "198.51.100.82"
    assert "docker exec calibre-web-automated python3 -c" in captured[0][1]
    assert "file:/calibre-library/metadata.db?mode=ro" in captured[0][1]

    # Soft-fail on SSH error, non-zero rc, and invalid JSON
    assert scs._fetch_calibre_books(ssh_runner=lambda *_a, **_kw: (1, "", "boom")) == []
    assert scs._fetch_calibre_books(ssh_runner=lambda *_a, **_kw: (0, "not-json", "")) == []

    def raising_ssh(*_a, **_kw):
        raise RuntimeError("ssh down")

    assert scs._fetch_calibre_books(ssh_runner=raising_ssh) == []

    # Local SQLite DB override (verifies real SQL query against Calibre schema)
    db_file = tmp_path / "metadata.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, author_sort TEXT)")
    conn.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INTEGER, author INTEGER)")
    conn.execute("INSERT INTO books VALUES (1, 'Cage of Souls', 'Tchaikovsky, Adrian')")
    conn.execute("INSERT INTO books VALUES (2, 'Fallback Author Book', 'Doe, Jane')")
    conn.execute("INSERT INTO authors VALUES (10, 'Adrian Tchaikovsky')")
    conn.execute("INSERT INTO books_authors_link VALUES (1, 1, 10)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("CALIBRE_METADATA_DB_PATH", str(db_file))
    local_books = scs._fetch_calibre_books()
    assert local_books == [
        {"title": "Cage of Souls", "author": "Adrian Tchaikovsky"},
        {"title": "Fallback Author Book", "author": "Doe, Jane"},
    ]


def test_sync_seerr_cards_flips_shelfmark_books_and_skips_available(monkeypatch):
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    messages = [
        # Processing Shelfmark card matching Calibre -> should flip to Available
        {
            "id": "msg-book-match",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:00:00Z",
            "embeds": [
                _make_shelfmark_embed(
                    title="Book Request Automatically Approved: Cage of Souls (2019)",
                    author="Adrian Tchaikovsky",
                    requested_by="iacoley",
                    status="Processing",
                    progress="Searching",
                )
            ],
        },
        # Processing Shelfmark card NOT in Calibre -> remains untouched
        {
            "id": "msg-book-unmatched",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:05:00Z",
            "embeds": [
                _make_shelfmark_embed(
                    title="Book Request Automatically Approved: Winds of Winter (2027)",
                    author="George R. R. Martin",
                    requested_by="ryan",
                    status="Processing",
                )
            ],
        },
        # Already Available Shelfmark card -> skipped before Calibre lookup
        {
            "id": "msg-book-avail",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T11:00:00Z",
            "embeds": [
                _make_shelfmark_embed(
                    title="Book Request Automatically Approved: Dune (1965)",
                    author="Frank Herbert",
                    requested_by="ryan",
                    status="Available",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]

    calibre_calls = 0

    def fake_calibre_books() -> list[dict[str, str]]:
        nonlocal calibre_calls
        calibre_calls += 1
        return [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}]

    # Dry-run should not patch Discord and should not hit Seerr
    dry_client = FakeHttpClient(messages, webhooks, [], {})
    dry_res = scs.sync_seerr_cards(
        dry_run=True,
        http_client=dry_client,
        calibre_fetcher=fake_calibre_books,
    )
    assert calibre_calls == 1
    assert dry_client.patch_calls == []
    assert not any("/api/v1/" in url for url, _ in dry_client.get_calls)
    assert dry_res["candidates"] == 2
    assert dry_res["updated"] == 1
    assert dry_res["skipped"] == 1
    assert dry_res["errors"] == 0
    assert dry_res["changes"] == [
        {
            "message_id": "msg-book-match",
            "request_id": None,
            "title": "Cage of Souls",
            "media_type": "book",
            "old_status": "Processing",
            "new_status": "Available",
            "progress_updated": True,
            "dry_run": True,
        }
    ]

    # Live patch flips msg-book-match to Available with Calibre footer and strips Progress
    live_client = FakeHttpClient(messages, webhooks, [], {})
    live_res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=live_client,
        calibre_fetcher=fake_calibre_books,
    )
    assert live_res["updated"] == 1
    assert live_res["skipped"] == 1
    assert live_res["tracked_states"] == {
        "msg-book-match": {
            "status": "Available",
            "has_active_queue": False,
            "has_progress": False,
            "updated": True,
        },
        "msg-book-unmatched": {
            "status": "Processing",
            "has_active_queue": False,
            "has_progress": False,
            "updated": False,
        },
    }
    assert len(live_client.patch_calls) == 1
    patch_url, patch_body = live_client.patch_calls[0]
    assert patch_url.endswith(f"/webhooks/{scs.DEFAULT_WEBHOOK_ID}/wh-secret/messages/msg-book-match")
    patched_embed = patch_body["embeds"][0]
    assert patched_embed["color"] == scs.COLOR_AVAILABLE
    assert patched_embed["footer"]["text"] == "Status synced via Calibre • Available in Calibre"
    patched_fields = {f["name"]: f["value"] for f in patched_embed["fields"]}
    assert patched_fields["Request Status"] == "Available"
    assert "Progress" not in patched_fields

    # Already-Available book card alone must NOT invoke _fetch_calibre_books
    avail_only_client = FakeHttpClient([messages[2]], webhooks, [], {})
    monkeypatch.setattr(
        scs,
        "_fetch_calibre_books",
        lambda: (_ for _ in ()).throw(AssertionError("Calibre should not be called")),
    )
    avail_only_res = scs.sync_seerr_cards(dry_run=False, http_client=avail_only_client)
    assert avail_only_res["candidates"] == 0
    assert avail_only_res["updated"] == 0


def test_sync_seerr_cards_calibre_failure_soft_fails_without_disrupting_seerr(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs, "get_arr_config", lambda _svc: None)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    messages = [
        {
            "id": "msg-movie-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Seerr"},
            "timestamp": "2026-12-06T12:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
        {
            "id": "msg-book-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:00:00Z",
            "embeds": [_make_shelfmark_embed()],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 901,
                "status": 5,
                "createdAt": "2026-12-06T12:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
            }
        ],
    }]
    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-10-22", "posterPath": "/dune.jpg"},
    }

    # Case 1: Calibre fetcher raises -> movie still syncs, book is skipped without error
    def raising_calibre() -> list[dict[str, str]]:
        raise RuntimeError("Host 1 unreachable")

    client_raise = FakeHttpClient(messages, webhooks, seerr_pages, details)
    res_raise = scs.sync_seerr_cards(
        dry_run=False,
        http_client=client_raise,
        calibre_fetcher=raising_calibre,
    )
    assert res_raise["errors"] == 0
    assert res_raise["updated"] == 1
    assert res_raise["skipped"] == 1
    assert res_raise["changes"][0]["message_id"] == "msg-movie-1"
    assert res_raise["tracked_states"]["msg-book-1"]["updated"] is False

    # Case 2: Calibre fetcher returns empty -> movie still syncs, book is skipped
    client_empty = FakeHttpClient(messages, webhooks, seerr_pages, details)
    res_empty = scs.sync_seerr_cards(
        dry_run=False,
        http_client=client_empty,
        calibre_fetcher=list,
    )
    assert res_empty["errors"] == 0
    assert res_empty["updated"] == 1
    assert res_empty["skipped"] == 1
    assert res_empty["changes"][0]["message_id"] == "msg-movie-1"


def test_import_blocked_queue_classification_and_progress():
    items = [
        {"id": 1, "status": "completed", "trackedDownloadState": "importBlocked"},
        {"id": 2, "status": "completed", "trackedDownloadState": " ImportBlocked "},
        {"id": 3, "status": "completed", "trackedDownloadState": "importPending"},
        {"id": 4, "status": "completed", "trackedDownloadState": "importing"},
        {"id": 5, "status": "downloading", "trackedDownloadState": "downloading"},
        {"id": 6, "status": "failed", "trackedDownloadState": "failed"},
    ]
    downloading, importing, import_blocked = scs._classify_queue_items_detailed(items)
    assert [i["id"] for i in downloading] == [5]
    assert [i["id"] for i in importing] == [3, 4]
    assert [i["id"] for i in import_blocked] == [1, 2]

    compat_dl, compat_imp = scs._classify_queue_items(items)
    assert [i["id"] for i in compat_dl] == [5]
    assert [i["id"] for i in compat_imp] == [3, 4]

    # Movie (Radarr) importBlocked -> Stage 3 is '⚠️ Import Blocked', has_active_queue=True
    movie_req = {"id": 10, "status": 2, "media": {"mediaType": "movie", "tmdbId": 693134}}
    movie_detail = {"id": 693134, "title": "Dune: Part Two"}
    movie_movies = [{"id": 10, "tmdbId": 693134, "hasFile": False}]
    radarr_blocked_queue = [{
        "movieId": 10,
        "movie": {"tmdbId": 693134},
        "size": 1000,
        "sizeleft": 0,
        "status": "completed",
        "trackedDownloadState": "importBlocked",
    }]

    blocked_progress, blocked_active = scs._compute_media_progress_with_queue(
        "movie",
        movie_req,
        movie_detail,
        "Processing",
        set(),
        radarr_blocked_queue,
        movie_movies,
        [],
        [],
    )
    assert blocked_active is True
    assert blocked_progress == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "⚠️ Import Blocked\n"
        "⬜ Available on Plex"
    )
    assert all(len(line) <= 30 for line in blocked_progress.splitlines())

    # Movie (Radarr) importPending / importing still renders '⏳ Importing'
    for state in ("importPending", "importing"):
        radarr_imp_queue = [{
            "movieId": 10,
            "movie": {"tmdbId": 693134},
            "size": 1000,
            "sizeleft": 0,
            "status": "completed",
            "trackedDownloadState": state,
        }]
        imp_progress, imp_active = scs._compute_media_progress_with_queue(
            "movie",
            movie_req,
            movie_detail,
            "Processing",
            set(),
            radarr_imp_queue,
            movie_movies,
            [],
            [],
        )
        assert imp_active is True
        assert imp_progress == (
            "✅ Searching\n"
            "✅ Downloading\n"
            "⏳ Importing\n"
            "⬜ Available on Plex"
        )

    # Once all_imported=True, Stage 3 resolves to '✅ Importing'
    done_progress, _ = scs._compute_media_progress_with_queue(
        "movie",
        movie_req,
        movie_detail,
        "Processing",
        set(),
        radarr_blocked_queue,
        [{"id": 10, "tmdbId": 693134, "hasFile": True}],
        [],
        [],
    )
    assert done_progress == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "✅ Importing\n"
        "⏳ Syncing to Plex"
    )

    # TV (Sonarr) importBlocked alone -> Stage 2 is '✅ Downloading', Stage 3 is '⚠️ Import Blocked'
    tv_req = {"id": 20, "status": 2, "media": {"mediaType": "tv", "tmdbId": 95396, "tvdbId": 371980}}
    tv_detail = {"id": 95396, "name": "The Colour of Magic", "mediaInfo": {"tvdbId": 371980}}
    tv_series = [{
        "id": 77,
        "tvdbId": 371980,
        "tmdbId": 95396,
        "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 0, "episodeCount": 2, "totalEpisodeCount": 2}},
        ],
    }]
    sonarr_blocked_only = [{
        "seriesId": 77,
        "series": {"tvdbId": 371980, "tmdbId": 95396},
        "episode": {"seasonNumber": 1, "episodeNumber": 1},
        "size": 1000,
        "sizeleft": 0,
        "status": "completed",
        "trackedDownloadState": "importBlocked",
    }]
    tv_blocked_progress, tv_blocked_active = scs._compute_media_progress_with_queue(
        "tv", tv_req, tv_detail, "Processing", {1}, [], [], sonarr_blocked_only, tv_series
    )
    assert tv_blocked_active is True
    assert tv_blocked_progress == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "⚠️ Import Blocked\n"
        "⬜ Available on Plex\n"
        "Episodes: 0/2\n"
        "░░░░░░░░░░ 0%"
    )
    assert all(len(line) <= 30 for line in tv_blocked_progress.splitlines())

    # TV (Sonarr) importBlocked + active download -> Stage 2 renders bar, Stage 3 renders '⚠️ Import Blocked'
    sonarr_mixed = sonarr_blocked_only + [{
        "seriesId": 77,
        "series": {"tvdbId": 371980, "tmdbId": 95396},
        "episode": {"seasonNumber": 1, "episodeNumber": 2},
        "size": 1000,
        "sizeleft": 400,
        "timeleft": "00:05:00",
        "status": "downloading",
        "trackedDownloadState": "downloading",
    }]
    tv_mixed_progress, tv_mixed_active = scs._compute_media_progress_with_queue(
        "tv", tv_req, tv_detail, "Processing", {1}, [], [], sonarr_mixed, tv_series
    )
    assert tv_mixed_active is True
    assert tv_mixed_progress == (
        "✅ Searching\n"
        "⏳ Downloading (5m)\n"
        "▓▓▓▓▓▓░░░░ 60%\n"
        "⚠️ Import Blocked\n"
        "⬜ Available on Plex\n"
        "Episodes: 0/2\n"
        "░░░░░░░░░░ 0%"
    )
    assert all(len(line) <= 30 for line in tv_mixed_progress.splitlines())


def test_sync_seerr_cards_surfaces_import_blocked_for_old_card(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("SONARR_BASE_URL", TEST_SONARR_URL)
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    monkeypatch.delenv("RADARR_BASE_URL", raising=False)
    monkeypatch.delenv("RADARR_API_KEY", raising=False)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)
    monkeypatch.setattr(
        scs.time,
        "time",
        lambda: datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC).timestamp(),
    )

    messages = [{
        "id": "msg-tv-blocked",
        "webhook_id": scs.DEFAULT_WEBHOOK_ID,
        "timestamp": "2026-12-05T08:00:00Z",
        "embeds": [
            _make_embed(
                "Series Request Automatically Approved: Terry Pratchett's The Colour of Magic (2008)",
                status="Processing",
                requested_by="ryan",
                seasons="1",
                poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/colour.jpg",
            )
        ],
    }]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [{
            "id": 999,
            "status": 2,
            "createdAt": "2026-12-05T08:00:00Z",
            "requestedBy": {"username": "ryan"},
            "seasons": [{"seasonNumber": 1, "status": 2}],
            "media": {"mediaType": "tv", "tmdbId": 12345, "tvdbId": 81548, "status": 3},
        }],
    }]
    details = {
        ("tv", "12345"): {
            "name": "Terry Pratchett's The Colour of Magic",
            "firstAirDate": "2008-03-23",
            "posterPath": "/colour.jpg",
        }
    }
    arr_responses = {
        f"{TEST_SONARR_URL}/api/v3/queue": {
            "records": [{
                "seriesId": 55,
                "series": {"tvdbId": 81548, "tmdbId": 12345},
                "episode": {"seasonNumber": 1, "episodeNumber": 1},
                "size": 1000,
                "sizeleft": 0,
                "status": "completed",
                "trackedDownloadState": "importBlocked",
            }]
        },
        f"{TEST_SONARR_URL}/api/v3/series": [{
            "id": 55,
            "tvdbId": 81548,
            "tmdbId": 12345,
            "seasons": [
                {"seasonNumber": 1, "statistics": {"episodeFileCount": 0, "episodeCount": 2, "totalEpisodeCount": 2}},
            ],
        }],
    }

    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=client)

    assert res["errors"] == 0
    assert res["updated"] == 1
    assert res["tracked_states"]["msg-tv-blocked"] == {
        "status": "Processing",
        "has_active_queue": True,
        "has_progress": True,
        "updated": True,
    }
    assert len(client.patch_calls) == 1
    patched_fields = {f["name"]: f["value"] for f in client.patch_calls[0][1]["embeds"][0]["fields"]}
    assert "⚠️ Import Blocked" in patched_fields["Progress"]
    assert "✅ Downloading" in patched_fields["Progress"]


def test_tv_tmdb_tvdb_season_mismatch_progress():
    """TMDB-vs-TVDB season mismatch (e.g. Pokemon TMDB S25 vs Sonarr TVDB S1-S20) tracks queue and incomplete seasons."""
    tv_req = {
        "id": 701,
        "status": 2,
        "seasons": [{"seasonNumber": 25, "status": 2}],
        "media": {"mediaType": "tv", "tmdbId": 60572, "tvdbId": 76703, "status": 3},
    }
    tv_detail = {"name": "Pokemon", "firstAirDate": "1997-04-01"}
    sonarr_series = [{
        "id": 88,
        "tvdbId": 76703,
        "tmdbId": 60572,
        "seasons": [
            {
                "seasonNumber": 0,
                "monitored": True,
                "statistics": {"episodeFileCount": 0, "episodeCount": 10, "totalEpisodeCount": 10},
            },
            {
                "seasonNumber": 18,
                "monitored": True,
                "statistics": {"episodeFileCount": 48, "episodeCount": 48, "totalEpisodeCount": 48},
            },
            {
                "seasonNumber": 19,
                "monitored": True,
                "statistics": {"episodeFileCount": 10, "episodeCount": 25, "totalEpisodeCount": 25},
            },
            {
                "seasonNumber": 20,
                "monitored": False,
                "statistics": {"episodeFileCount": 0, "episodeCount": 20, "totalEpisodeCount": 20},
            },
        ],
    }]
    sonarr_queue = [{
        "seriesId": 88,
        "series": {"tvdbId": 76703, "tmdbId": 60572},
        "episode": {"seasonNumber": 19, "episodeNumber": 11},
        "size": 1000,
        "sizeleft": 600,
        "timeleft": "00:04:00",
        "status": "downloading",
        "trackedDownloadState": "downloading",
    }]

    progress, active = scs._compute_media_progress_with_queue(
        "tv",
        tv_req,
        tv_detail,
        "Processing",
        {25},
        [],
        [],
        sonarr_queue,
        sonarr_series,
    )
    assert active is True
    assert progress == (
        "✅ Searching\n"
        "⏳ Downloading (4m)\n"
        "▓▓▓▓░░░░░░ 40%\n"
        "⬜ Importing\n"
        "⬜ Available on Plex\n"
        "Episodes: 10/25\n"
        "▓▓▓▓░░░░░░ 40%"
    )

    # Multi-season mismatch (e.g. S19 queued + S20 monitored incomplete) renders season bar using relevant_seasons
    sonarr_series[0]["seasons"][3]["monitored"] = True
    multi_progress, multi_active = scs._compute_media_progress_with_queue(
        "tv",
        tv_req,
        tv_detail,
        "Processing",
        {25},
        [],
        [],
        sonarr_queue,
        sonarr_series,
    )
    assert multi_active is True
    assert "Episodes: 10/45" in multi_progress
    assert "Seasons: 0/2 complete" in multi_progress


def test_sync_seerr_cards_triggers_now_available_publisher_and_fails_soft(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("SONARR_BASE_URL", TEST_SONARR_URL)
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    monkeypatch.delenv("RADARR_BASE_URL", raising=False)
    monkeypatch.delenv("RADARR_API_KEY", raising=False)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    partial_progress = (
        "✅ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex\n"
        "Episodes: 12/24\n"
        "▓▓▓▓▓░░░░░ 50%\n"
        "Seasons: 1/2 complete\n"
        "▓▓▓▓▓░░░░░ 50%"
    )

    messages = [
        {
            "id": "msg-movie-avail",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
        {
            "id": "msg-tv-partial-unchanged",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T08:05:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Andor (2022)",
                    status="Partially Available",
                    requested_by="ryan",
                    seasons="1, 2",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/andor.jpg",
                    progress=partial_progress,
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 801,
                "status": 5,
                "createdAt": "2026-12-06T08:00:00Z",
                "requestedBy": {"username": "ryan"},
                "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
            },
            {
                "id": 802,
                "status": 2,
                "createdAt": "2026-12-06T08:05:00Z",
                "requestedBy": {"username": "ryan"},
                "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 2}],
                "media": {"mediaType": "tv", "tmdbId": 83867, "tvdbId": 391025, "status": 4},
            },
        ],
    }]
    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
        ("tv", "83867"): {
            "name": "Andor",
            "firstAirDate": "2022-09-21",
            "posterPath": "/andor.jpg",
            "mediaInfo": {
                "tvdbId": 391025,
                "seasons": [{"seasonNumber": 1, "status": 5}, {"seasonNumber": 2, "status": 3}],
            },
        },
    }
    arr_responses = {
        f"{TEST_SONARR_URL}/api/v3/queue": {"records": []},
        f"{TEST_SONARR_URL}/api/v3/series": [{
            "id": 12,
            "tvdbId": 391025,
            "tmdbId": 83867,
            "seasons": [
                {"seasonNumber": 1, "statistics": {"episodeFileCount": 12, "episodeCount": 12, "totalEpisodeCount": 12}},
                {"seasonNumber": 2, "statistics": {"episodeFileCount": 0, "episodeCount": 12, "totalEpisodeCount": 12}},
            ],
        }],
    }

    published_calls: list[dict[str, Any]] = []

    def fake_publish(**kwargs: Any) -> dict[str, Any]:
        published_calls.append(kwargs)
        return {"action": "posted"}

    monkeypatch.setattr(scs, "publish_seerr_availability", fake_publish)

    # dry_run=True and publish_now_available=False must NOT call publisher
    dry_client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    scs.sync_seerr_cards(dry_run=True, http_client=dry_client)
    assert published_calls == []

    disabled_client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    scs.sync_seerr_cards(dry_run=False, http_client=disabled_client, publish_now_available=False)
    assert published_calls == []

    # Live run invokes publisher for Available AND unchanged Partially Available card
    live_client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=live_client)
    assert res["errors"] == 0
    assert res["updated"] == 1
    assert res["skipped"] == 1
    assert [c["req"]["id"] for c in published_calls] == [801, 802]
    assert published_calls[0]["discord_token"] == TEST_DISCORD_TOKEN
    assert published_calls[0]["sonarr_series"] is None
    assert published_calls[1]["requested_seasons"] == {1, 2}
    assert isinstance(published_calls[1]["sonarr_series"], list)

    # Publisher exception fails soft without breaking #media-requests sync
    def broken_publish(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("now-available webhook unreachable")

    monkeypatch.setattr(scs, "publish_seerr_availability", broken_publish)
    failsoft_client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    failsoft_res = scs.sync_seerr_cards(dry_run=False, http_client=failsoft_client)
    assert failsoft_res["errors"] == 0
    assert failsoft_res["updated"] == 1
    assert len(failsoft_client.patch_calls) == 1


def test_seerr_404_negative_cache_persists_and_skips_http_while_500_is_not_cached(tmp_path, monkeypatch):
    import requests

    cache_file = tmp_path / "seerr_404_cache.json"
    monkeypatch.setenv("SEERR_404_CACHE_PATH", str(cache_file))

    now_ts = 1_800_000_000.0
    monkeypatch.setattr(scs.time, "time", lambda: now_ts)

    # Corrupt cache file fails soft to empty
    cache_file.write_text("{corrupt-json", encoding="utf-8")
    assert scs._load_404_cache(cache_file) == {}

    # Unwritable path fails soft on save
    bad_parent = tmp_path / "not_a_dir"
    bad_parent.write_text("file", encoding="utf-8")
    scs._save_404_cache(bad_parent / "cache.json", {"movie:1": now_ts})

    calls: list[str] = []

    class StatusHttpClient:
        def __init__(self, status_by_path: dict[str, int]):
            self.status_by_path = status_by_path

        def get(self, url: str, headers: dict[str, str] | None = None, timeout: int = 15):
            calls.append(url)
            for suffix, code in self.status_by_path.items():
                if url.endswith(suffix):
                    if code == 404:
                        resp = requests.Response()
                        resp.status_code = 404
                        raise requests.HTTPError("404 Not Found", response=resp)
                    if code == 500:
                        resp = requests.Response()
                        resp.status_code = 500
                        raise requests.HTTPError("500 Server Error", response=resp)
                    return FakeResponse({"id": 123, "title": "Recovered"})
            return FakeResponse({}, status_code=404)

    # Run 1: 404 is persisted; 500 is NOT persisted
    client1 = StatusHttpClient({"/movie/999001": 404, "/tv/999002": 500})
    assert (
        scs._fetch_seerr_detail_memoized(
            client1, TEST_SEERR_URL, TEST_SEERR_KEY, "movie", 999001, {}
        )
        is None
    )
    assert (
        scs._fetch_seerr_detail_memoized(
            client1, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 999002, {}
        )
        is None
    )
    assert len(calls) == 2

    persisted = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "movie:999001" in persisted
    assert "tv:999002" not in persisted

    # Run 2 (fresh in-memory cache): movie/999001 skips HTTP, tv/999002 retries HTTP
    calls.clear()
    client2 = StatusHttpClient({"/movie/999001": 404, "/tv/999002": 500})
    assert (
        scs._fetch_seerr_detail_memoized(
            client2, TEST_SEERR_URL, TEST_SEERR_KEY, "movie", 999001, {}
        )
        is None
    )
    assert (
        scs._fetch_seerr_detail_memoized(
            client2, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 999002, {}
        )
        is None
    )
    assert calls == [f"{TEST_SEERR_URL}/api/v1/tv/999002"]

    # Expired TTL entry is pruned and re-queried
    calls.clear()
    expired_ts = now_ts - scs.SEERR_404_TTL_SECONDS - 10.0
    scs._save_404_cache(cache_file, {"movie:999001": expired_ts})
    assert scs._load_404_cache(cache_file) == {}
    cache_file.write_text(json.dumps({"movie:999001": expired_ts}), encoding="utf-8")
    client3 = StatusHttpClient({"/movie/999001": 200})
    detail = scs._fetch_seerr_detail_memoized(
        client3, TEST_SEERR_URL, TEST_SEERR_KEY, "movie", 999001, {}
    )
    assert detail == {"id": 123, "title": "Recovered"}
    assert calls == [f"{TEST_SEERR_URL}/api/v1/movie/999001"]


def test_seerr_404_negative_cache_in_sync_seerr_cards(tmp_path, monkeypatch):
    cache_file = tmp_path / "sync_404_cache.json"
    monkeypatch.setenv("SEERR_404_CACHE_PATH", str(cache_file))
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs, "get_arr_config", lambda _svc: None)

    messages = [
        {
            "id": "msg-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T12:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Deleted Movie (2020)",
                    status="Processing",
                    requested_by="ryan",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/deleted.jpg",
                )
            ],
        }
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [
        {
            "pageInfo": {"pages": 1},
            "results": [
                {
                    "id": 301,
                    "status": 2,
                    "createdAt": "2026-12-06T12:00:00Z",
                    "requestedBy": {"username": "ryan"},
                    "media": {"mediaType": "movie", "tmdbId": 777666, "status": 3},
                }
            ],
        }
    ]

    # Run 1: FakeHttpClient returns 404 for movie/777666 -> cached on disk
    client1 = FakeHttpClient(messages, webhooks, seerr_pages, details={})
    scs.sync_seerr_cards(dry_run=True, http_client=client1)
    assert any(u.endswith("/api/v1/movie/777666") for u, _ in client1.get_calls)
    assert "movie:777666" in json.loads(cache_file.read_text(encoding="utf-8"))

    # Run 2: subsequent sync skips /api/v1/movie/777666 HTTP lookup
    client2 = FakeHttpClient(messages, webhooks, seerr_pages, details={})
    scs.sync_seerr_cards(dry_run=True, http_client=client2)
    assert not any(u.endswith("/api/v1/movie/777666") for u, _ in client2.get_calls)


def test_seerr_500_unable_to_retrieve_cached_while_generic_500_not_cached(tmp_path, monkeypatch):
    import requests

    cache_file = tmp_path / "seerr_500_cache.json"
    monkeypatch.setenv("SEERR_404_CACHE_PATH", str(cache_file))
    monkeypatch.setattr(scs.time, "time", lambda: 1_800_000_000.0)

    calls: list[str] = []

    def _make_response(status_code: int, body: bytes) -> requests.Response:
        resp = requests.Response()
        resp.status_code = status_code
        resp._content = body
        return resp

    class Seerr500HttpClient:
        def get(self, url: str, headers: dict[str, str] | None = None, timeout: int = 15):
            calls.append(url)
            if url.endswith("/tv/111001"):
                resp = _make_response(500, b'{"message": "Unable to retrieve series."}')
                raise requests.HTTPError("500 Internal Server Error", response=resp)
            if url.endswith("/movie/111002"):
                # Direct FakeResponse (raise_for_status raises RuntimeError without .response)
                return FakeResponse({"message": "unable to retrieve movie."}, status_code=500)
            if url.endswith("/tv/111003"):
                resp = _make_response(500, b'{"message": "Internal database error"}')
                raise requests.HTTPError("500 Internal Server Error", response=resp)
            return FakeResponse({"id": 1}, status_code=200)

    client = Seerr500HttpClient()
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 111001, {}) is None
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "movie", 111002, {}) is None
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 111003, {}) is None
    assert len(calls) == 3

    persisted = json.loads(cache_file.read_text(encoding="utf-8"))
    assert "tv:111001" in persisted
    assert "movie:111002" in persisted
    assert "tv:111003" not in persisted

    # Second run (fresh in-memory cache): missing-TMDB 500s are skipped, generic 500 is retried
    calls.clear()
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 111001, {}) is None
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "movie", 111002, {}) is None
    assert scs._fetch_seerr_detail_memoized(client, TEST_SEERR_URL, TEST_SEERR_KEY, "tv", 111003, {}) is None
    assert calls == [f"{TEST_SEERR_URL}/api/v1/tv/111003"]


def test_get_plex_config_and_fetch_plex_audiobooks(tmp_path, monkeypatch):
    monkeypatch.delenv("PLEX_BASE_URL", raising=False)
    monkeypatch.delenv("PLEX_TOKEN", raising=False)

    missing_file = tmp_path / "missing.json"
    assert scs.get_plex_config(missing_file) is None

    env_file = tmp_path / "env.json"
    env_file.write_text(
        json.dumps({
            "PLEX_BASE_URL": "https://198.51.100.13:32400/",
            "PLEX_TOKEN": "test-plex-token",
        }),
        encoding="utf-8",
    )
    assert scs.get_plex_config(env_file) == ("https://198.51.100.13:32400", "test-plex-token")

    monkeypatch.setenv("PLEX_BASE_URL", "https://198.51.100.13:32400/")
    monkeypatch.setenv("PLEX_TOKEN", "test-plex-token")

    seen_requests: list[tuple[str, dict[str, str] | None]] = []

    class PlexHttpClient:
        def __init__(self, response: Any = None, exc: Exception | None = None):
            self.response = response
            self.exc = exc

        def get(self, url: str, headers: dict[str, str] | None = None, timeout: int = 15):
            seen_requests.append((url, headers))
            if self.exc:
                raise self.exc
            return self.response

    ok_payload = {
        "MediaContainer": {
            "Metadata": [
                {
                    "title": "The Lions of Al-Rassan",
                    "parentTitle": "Guy Gavriel Kay",
                    "ratingKey": "450",
                    "thumb": "/library/metadata/450/thumb/1",
                },
                {"title": "Unlinked Book", "parentTitle": "Unknown"},
                {"title": "", "parentTitle": "Ignored"},
            ]
        }
    }
    books = scs._fetch_plex_audiobooks(http_client=PlexHttpClient(FakeResponse(ok_payload)))
    assert books == [
        {
            "title": "The Lions of Al-Rassan",
            "author": "Guy Gavriel Kay",
            "rating_key": "450",
            "thumb": "/library/metadata/450/thumb/1",
        },
        {
            "title": "Unlinked Book",
            "author": "Unknown",
            "rating_key": "",
            "thumb": "",
        },
    ]
    assert seen_requests == [
        (
            "https://198.51.100.13:32400/library/sections/4/all?type=9",
            {"X-Plex-Token": "test-plex-token", "Accept": "application/json"},
        )
    ]

    # Soft-fail on HTTP error or unconfigured Plex
    assert scs._fetch_plex_audiobooks(http_client=PlexHttpClient(exc=RuntimeError("plex down"))) == []
    monkeypatch.delenv("PLEX_BASE_URL", raising=False)
    monkeypatch.delenv("PLEX_TOKEN", raising=False)
    monkeypatch.setattr(scs, "get_plex_config", lambda: None)
    assert scs._fetch_plex_audiobooks(http_client=PlexHttpClient(FakeResponse(ok_payload))) == []


def test_sync_seerr_cards_matches_plex_audiobooks_and_rewrites_title(monkeypatch):
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    messages = [
        {
            "id": "msg-audiobook-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:00:00Z",
            "embeds": [
                _make_shelfmark_embed(
                    title="Book Request Automatically Approved: The Lions of Al-Rassan (1995)",
                    author="Guy Gavriel Kay",
                    requested_by="ryan",
                    status="Processing",
                    progress="Searching",
                )
            ],
        },
        {
            "id": "msg-ebook-1",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:05:00Z",
            "embeds": [
                _make_shelfmark_embed(
                    title="Book Request Automatically Approved: Cage of Souls (2019)",
                    author="Adrian Tchaikovsky",
                    requested_by="iacoley",
                    status="Processing",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]

    live_client = FakeHttpClient(messages, webhooks, [], {})
    res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=live_client,
        calibre_fetcher=lambda: [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}],
        plex_audiobook_fetcher=lambda: [
            {"title": "The Lions of Al-Rassan", "author": "Guy Gavriel Kay"}
        ],
    )

    assert res["errors"] == 0
    assert res["updated"] == 2
    assert res["skipped"] == 0
    assert len(live_client.patch_calls) == 2

    # First patched card: matched via Plex Audiobooks
    _, audiobook_patch = live_client.patch_calls[0]
    audiobook_embed = audiobook_patch["embeds"][0]
    assert audiobook_embed["title"] == (
        "Audiobook Request Automatically Approved: The Lions of Al-Rassan (1995)"
    )
    assert audiobook_embed["color"] == scs.COLOR_AVAILABLE
    assert audiobook_embed["footer"]["text"] == (
        "Status synced via Plex • Available on Plex Audiobooks"
    )
    audiobook_fields = {f["name"]: f["value"] for f in audiobook_embed["fields"]}
    assert audiobook_fields["Request Status"] == "Available"
    assert "Progress" not in audiobook_fields

    # Second patched card: matched via Calibre, title stays Book Request
    _, ebook_patch = live_client.patch_calls[1]
    ebook_embed = ebook_patch["embeds"][0]
    assert ebook_embed["title"] == "Book Request Automatically Approved: Cage of Souls (2019)"
    assert ebook_embed["footer"]["text"] == "Status synced via Calibre • Available in Calibre"

    # Plex fetcher failure fails soft without breaking Calibre sync
    soft_client = FakeHttpClient(messages, webhooks, [], {})
    soft_res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=soft_client,
        calibre_fetcher=lambda: [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}],
        plex_audiobook_fetcher=lambda: (_ for _ in ()).throw(RuntimeError("plex timeout")),
    )
    assert soft_res["errors"] == 0
    assert soft_res["updated"] == 2
    assert {c["message_id"]: (c["old_status"], c["new_status"]) for c in soft_res["changes"]} == {
        "msg-audiobook-1": ("Processing", "Processing"),
        "msg-ebook-1": ("Processing", "Available"),
    }


def test_restore_attachment_urls_rewrites_cdn_and_preserves_external():
    attachments = [
        {
            "id": "1579378400739467325",
            "filename": "hardcover_445946.jpg",
            "url": "https://cdn.discordapp.com/attachments/1453427860793463000/1579378400739467325/hardcover_445946.jpg?ex=abc&is=def&hm=123",
            "proxy_url": "https://media.discordapp.net/attachments/1453427860793463000/1579378400739467325/hardcover_445946.jpg?ex=abc&is=def&hm=123",
        },
        {
            "id": "1579378400739467999",
            "filename": "banner_art.png",
            "url": "https://cdn.discordapp.com/attachments/1453427860793463000/1579378400739467999/banner_art.png",
        },
    ]

    embed = {
        "title": "Test Card",
        "thumbnail": {
            "url": "https://cdn.discordapp.com/attachments/1453427860793463000/1579378400739467325/hardcover_445946.jpg?ex=zzz",
        },
        "image": {
            "url": "https://media.discordapp.net/attachments/1453427860793463000/1579378400739467325/hardcover_445946.jpg?ex=abc&is=def&hm=123",
        },
        "author": {
            "name": "Shelfmark",
            "icon_url": "https://cdn.discordapp.com/attachments/1453427860793463000/1579378400739467999/banner_art.png?ex=999",
        },
        "footer": {
            "text": "Synced",
            "icon_url": "https://example.com/static/icon.png",
        },
    }
    orig_snapshot = copy.deepcopy(embed)

    restored = scs._restore_attachment_urls(embed, attachments)
    assert embed == orig_snapshot  # does not mutate input
    assert restored["thumbnail"]["url"] == "attachment://hardcover_445946.jpg"
    assert restored["image"]["url"] == "attachment://hardcover_445946.jpg"
    assert restored["author"]["icon_url"] == "attachment://banner_art.png"
    assert restored["footer"]["icon_url"] == "https://example.com/static/icon.png"

    # External URLs are preserved unchanged; empty/None/partial attachments still rewrite CDN URLs
    external_embed = {
        "thumbnail": {"url": "https://image.tmdb.org/t/p/w600_and_h900_bestv2/poster.jpg"},
    }
    assert scs._restore_attachment_urls(external_embed, attachments) == external_embed

    for missing_atts in ([], None, [{"id": "999", "filename": "unrelated.png", "url": "https://example.com/u.png"}]):
        restored_no_atts = scs._restore_attachment_urls(embed, missing_atts)
        assert restored_no_atts["thumbnail"]["url"] == "attachment://hardcover_445946.jpg"
        assert restored_no_atts["image"]["url"] == "attachment://hardcover_445946.jpg"
        assert restored_no_atts["author"]["icon_url"] == "attachment://banner_art.png"
        assert restored_no_atts["footer"]["icon_url"] == "https://example.com/static/icon.png"

    # URL-decoded filename, already-restored attachment://, and unsafe/non-CDN URL handling
    edge_embed = {
        "thumbnail": {
            "url": "https://media.discordapp.net/attachments/1453427860793463000/1579378400739467325/hardcover%20445946.jpg?ex=1&is=2#frag",
        },
        "image": {"url": "attachment://already_set.jpg"},
        "author": {
            "icon_url": "https://cdn.discordapp.com/attachments/1453427860793463000/1579378400739467325/bad%2Ftraversal.jpg",
        },
        "footer": {
            "icon_url": "https://cdn.discordapp.com/avatars/12345/avatar.png",
        },
    }
    edge_restored = scs._restore_attachment_urls(edge_embed, [])
    assert edge_restored["thumbnail"]["url"] == "attachment://hardcover 445946.jpg"
    assert edge_restored["image"]["url"] == "attachment://already_set.jpg"
    assert edge_restored["author"]["icon_url"] == edge_embed["author"]["icon_url"]
    assert edge_restored["footer"]["icon_url"] == edge_embed["footer"]["icon_url"]


def test_sync_seerr_cards_preserves_shelfmark_attachment_urls(monkeypatch):
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    cdn_url = (
        "https://cdn.discordapp.com/attachments/1453427860793463000/"
        "1579378400739467325/hardcover_445946.jpg?ex=6b17&is=6b16&hm=abcd"
    )
    proxy_url = (
        "https://media.discordapp.net/attachments/1453427860793463000/"
        "1579378400739467325/hardcover_445946.jpg?ex=6b17&is=6b16&hm=abcd"
    )
    external_thumb = "https://image.tmdb.org/t/p/w600_and_h900_bestv2/external_cover.jpg"

    primary_embed = _make_shelfmark_embed(
        title="Book Request Automatically Approved: The Lions of Al-Rassan (1995)",
        author="Guy Gavriel Kay",
        requested_by="mike",
        status="Processing",
    )
    primary_embed["thumbnail"] = {
        "url": cdn_url,
        "proxy_url": proxy_url,
        "width": 893,
        "height": 1360,
    }
    secondary_embed = {
        "title": "Extra Info",
        "image": {"url": proxy_url, "width": 893, "height": 1360},
        "thumbnail": {"url": external_thumb},
    }

    messages = [
        {
            "id": "msg-shelfmark-att",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-07T06:05:54Z",
            "attachments": [
                {
                    "id": "1579378400739467325",
                    "filename": "hardcover_445946.jpg",
                    "url": cdn_url,
                    "proxy_url": proxy_url,
                }
            ],
            "embeds": [primary_embed, secondary_embed],
        }
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]

    client = FakeHttpClient(messages, webhooks, [], {})
    res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=client,
        calibre_fetcher=list,
        plex_audiobook_fetcher=lambda: [
            {"title": "The Lions of Al-Rassan", "author": "Guy Gavriel Kay"}
        ],
    )

    assert res["errors"] == 0
    assert res["updated"] == 1
    assert len(client.patch_calls) == 1

    _, patch_body = client.patch_calls[0]
    patched_primary = patch_body["embeds"][0]
    patched_secondary = patch_body["embeds"][1]
    assert patched_primary["thumbnail"] == {"url": "attachment://hardcover_445946.jpg"}
    assert patched_secondary["image"] == {"url": "attachment://hardcover_445946.jpg"}
    assert patched_secondary["thumbnail"] == {"url": external_thumb}


def test_build_updated_embed_action_link_and_dedup():
    plex_url = "https://app.plex.tv/desktop#!/server/srv123/details?key=%2Flibrary%2Fmetadata%2F501"
    orig = _make_embed(
        "Movie Request Automatically Approved: Arrival (2016)",
        status="Processing",
    )

    # Non-Available status ignores action_link
    proc = scs.build_updated_embed(
        orig,
        new_status="Processing",
        new_color=scs.COLOR_PROCESSING,
        footer_suffix="Processing",
        action_link=("Watch on Plex", plex_url),
    )
    assert all(f["name"].lower() != "plex" for f in proc["fields"])

    # Available adds inline Plex field
    avail = scs.build_updated_embed(
        orig,
        new_status="Available",
        new_color=scs.COLOR_AVAILABLE,
        footer_suffix="Available on Plex",
        action_link=("Watch on Plex", plex_url),
    )
    plex_fields = [f for f in avail["fields"] if f["name"] == "Plex"]
    assert plex_fields == [
        {"name": "Plex", "value": f"[Watch on Plex]({plex_url})", "inline": True}
    ]

    # Existing duplicate/lowercase Plex fields are updated & collapsed to 1 field
    with_dups = copy.deepcopy(avail)
    with_dups["fields"].append({"name": "plex", "value": "old", "inline": False})
    new_url = "https://app.plex.tv/desktop#!/server/srv123/details?key=%2Flibrary%2Fmetadata%2F999"
    deduped = scs.build_updated_embed(
        with_dups,
        new_status="Available",
        new_color=scs.COLOR_AVAILABLE,
        footer_suffix="Available on Plex",
        action_link=("Watch on Plex", new_url),
    )
    plex_fields_2 = [f for f in deduped["fields"] if f["name"].lower() == "plex"]
    assert plex_fields_2 == [
        {"name": "Plex", "value": f"[Watch on Plex]({new_url})", "inline": True}
    ]


def test_sync_seerr_cards_attaches_watch_on_plex_links(monkeypatch):
    plex_url = "https://198.51.100.13:32400"
    machine_id = "machine-id-xyz"
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("PLEX_BASE_URL", plex_url)
    monkeypatch.setenv("PLEX_TOKEN", "test-plex-token")
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs, "get_arr_config", lambda _svc: None)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    messages = [
        {
            "id": "msg-rk",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T08:00:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Dune (2021)",
                    status="Processing",
                    requested_by="Alice",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/dune.jpg",
                )
            ],
        },
        {
            "id": "msg-direct-url",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T08:05:00Z",
            "embeds": [
                _make_embed(
                    "Series Request Automatically Approved: Severance (2022)",
                    status="Processing",
                    requested_by="Bob",
                    seasons="1",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/sev.jpg",
                )
            ],
        },
        {
            "id": "msg-media-url",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "timestamp": "2026-12-06T08:10:00Z",
            "embeds": [
                _make_embed(
                    "Movie Request Automatically Approved: Arrival (2016)",
                    status="Processing",
                    requested_by="Cara",
                    poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/arrival.jpg",
                )
            ],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    seerr_pages = [{
        "pageInfo": {"pages": 1},
        "results": [
            {
                "id": 901,
                "status": 5,
                "createdAt": "2026-12-06T08:00:00Z",
                # Intentionally omit requestedBy so fallback from card["requested_by"] is verified
                "media": {"mediaType": "movie", "tmdbId": 438631, "status": 5},
            },
            {
                "id": 902,
                "status": 5,
                "createdAt": "2026-12-06T08:05:00Z",
                "requestedBy": {"displayName": "Bob"},
                "seasons": [{"seasonNumber": 1, "status": 5}],
                "media": {"mediaType": "tv", "tmdbId": 95396, "status": 5},
            },
            {
                "id": 903,
                "status": 5,
                "createdAt": "2026-12-06T08:10:00Z",
                "requestedBy": {"displayName": "Cara"},
                "media": {
                    "mediaType": "movie",
                    "tmdbId": 329865,
                    "status": 5,
                    "mediaUrl": "https://app.plex.tv/desktop#!/server/seerr-srv/details?key=%2Flibrary%2Fmetadata%2F888",
                },
            },
        ],
    }]
    details = {
        ("movie", "438631"): {"title": "Dune", "releaseDate": "2021-09-15", "posterPath": "/dune.jpg"},
        ("tv", "95396"): {"name": "Severance", "firstAirDate": "2022-02-18", "posterPath": "/sev.jpg"},
        ("movie", "329865"): {"title": "Arrival", "releaseDate": "2016-11-11", "posterPath": "/arrival.jpg"},
    }
    arr_responses = {
        f"{plex_url}/identity": {"MediaContainer": {"machineIdentifier": machine_id}},
    }

    pub_calls: list[dict[str, Any]] = []

    def fake_pub(**kwargs: Any) -> dict[str, Any]:
        pub_calls.append(kwargs)
        req_id = kwargs["req"]["id"]
        if req_id == 901:
            return {"action": "posted", "rating_key": "501"}
        if req_id == 902:
            return {
                "action": "posted",
                "plex_web_url": "https://app.plex.tv/desktop#!/server/direct-srv/details?key=%2Flibrary%2Fmetadata%2F777",
            }
        return {"action": "noop", "reason": "already_published"}

    monkeypatch.setattr(scs, "publish_seerr_availability", fake_pub)

    client = FakeHttpClient(messages, webhooks, seerr_pages, details, arr_responses=arr_responses)
    res = scs.sync_seerr_cards(dry_run=False, http_client=client)

    assert res["errors"] == 0
    assert res["updated"] == 3
    assert len(client.patch_calls) == 3

    # Card 1 fallback requestedBy was populated for publish_seerr_availability
    assert pub_calls[0]["req"]["requestedBy"] == {"displayName": "Alice"}

    fields_by_msg = {
        url.rsplit("/", 1)[-1]: {f["name"]: f for f in body["embeds"][0]["fields"]}
        for url, body in client.patch_calls
    }
    assert fields_by_msg["msg-rk"]["Plex"] == {
        "name": "Plex",
        "value": (
            f"[Watch on Plex](https://app.plex.tv/desktop#!/server/{machine_id}"
            "/details?key=%2Flibrary%2Fmetadata%2F501)"
        ),
        "inline": True,
    }
    assert fields_by_msg["msg-direct-url"]["Plex"] == {
        "name": "Plex",
        "value": (
            "[Watch on Plex](https://app.plex.tv/desktop#!/server/direct-srv"
            "/details?key=%2Flibrary%2Fmetadata%2F777)"
        ),
        "inline": True,
    }
    assert fields_by_msg["msg-media-url"]["Plex"] == {
        "name": "Plex",
        "value": (
            "[Watch on Plex](https://app.plex.tv/desktop#!/server/seerr-srv"
            "/details?key=%2Flibrary%2Fmetadata%2F888)"
        ),
        "inline": True,
    }


def test_sync_seerr_cards_shelfmark_plex_link_and_now_available_publishing(monkeypatch):
    plex_url = "https://198.51.100.13:32400"
    machine_id = "plex-books-srv"
    monkeypatch.setenv("PLEX_BASE_URL", plex_url)
    monkeypatch.setenv("PLEX_TOKEN", "test-plex-token")
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)

    cdn_url = (
        "https://cdn.discordapp.com/attachments/1453427860793463000/"
        "1579378400739467325/hardcover_445946.jpg?ex=6b17&is=6b16&hm=abcd"
    )
    external_cover = "https://covers.example.com/cage_of_souls.jpg"

    audio_embed = _make_shelfmark_embed(
        title="Book Request Automatically Approved: The Lions of Al-Rassan (1995)",
        author="Guy Gavriel Kay",
        requested_by="ryan",
        status="Processing",
    )
    audio_embed["thumbnail"] = {"url": cdn_url, "width": 600, "height": 900}

    ebook_embed = _make_shelfmark_embed(
        title="Book Request Automatically Approved: Cage of Souls (2019)",
        author="Adrian Tchaikovsky",
        requested_by="laura",
        status="Processing",
    )
    ebook_embed["thumbnail"] = {"url": external_cover, "width": 600, "height": 900}

    messages = [
        {
            "id": "msg-audio-link",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:00:00Z",
            "attachments": [
                {
                    "id": "1579378400739467325",
                    "filename": "hardcover_445946.jpg",
                    "url": cdn_url,
                }
            ],
            "embeds": [audio_embed],
        },
        {
            "id": "msg-ebook-pub",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-06T12:05:00Z",
            "embeds": [ebook_embed],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]
    arr_responses = {
        f"{plex_url}/identity": {"MediaContainer": {"machineIdentifier": machine_id}},
    }

    import tools.now_available_publisher as nap

    book_pub_calls: list[dict[str, Any]] = []

    def fake_book_pub(**kwargs: Any) -> dict[str, Any]:
        book_pub_calls.append(kwargs)
        return {"action": "posted"}

    assert not hasattr(scs, "publish_book_availability")
    monkeypatch.setattr(nap, "publish_book_availability", fake_book_pub)

    plex_books = [
        {
            "title": "The Lions of Al-Rassan",
            "author": "Guy Gavriel Kay",
            "rating_key": "450",
            "thumb": "/library/metadata/450/thumb/1",
        }
    ]
    calibre_books = [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}]

    # dry_run=True and publish_now_available=False must NOT call publish_book_availability
    dry_client = FakeHttpClient(messages, webhooks, [], {}, arr_responses=arr_responses)
    dry_res = scs.sync_seerr_cards(
        dry_run=True,
        http_client=dry_client,
        calibre_fetcher=lambda: calibre_books,
        plex_audiobook_fetcher=lambda: plex_books,
    )
    assert dry_res["updated"] == 2
    assert book_pub_calls == []

    no_pub_client = FakeHttpClient(messages, webhooks, [], {}, arr_responses=arr_responses)
    scs.sync_seerr_cards(
        dry_run=False,
        publish_now_available=False,
        http_client=no_pub_client,
        calibre_fetcher=lambda: calibre_books,
        plex_audiobook_fetcher=lambda: plex_books,
    )
    assert book_pub_calls == []

    # Live run also must NOT call publish_book_availability (Shelfmark webhooks already post #now-available),
    # while still updating #media-requests cards and attaching Listen on Plex to audiobook card.
    live_client = FakeHttpClient(messages, webhooks, [], {}, arr_responses=arr_responses)
    live_res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=live_client,
        calibre_fetcher=lambda: calibre_books,
        plex_audiobook_fetcher=lambda: plex_books,
    )
    assert live_res["errors"] == 0
    assert live_res["updated"] == 2
    assert book_pub_calls == []

    expected_plex_url = (
        f"https://app.plex.tv/desktop#!/server/{machine_id}/details?key=%2Flibrary%2Fmetadata%2F450"
    )

    # #media-requests PATCH preserves attachment:// and attaches Listen on Plex for audiobook only
    _, audio_patch = live_client.patch_calls[0]
    patched_audio = audio_patch["embeds"][0]
    assert patched_audio["thumbnail"] == {"url": "attachment://hardcover_445946.jpg"}
    assert {
        "name": "Plex",
        "value": f"[Listen on Plex]({expected_plex_url})",
        "inline": True,
    } in patched_audio["fields"]

    _, ebook_patch = live_client.patch_calls[1]
    patched_ebook = ebook_patch["embeds"][0]
    assert all(f["name"].lower() != "plex" for f in patched_ebook["fields"])


def test_get_shelfmark_config_env_file_and_soft_fail(tmp_path, monkeypatch):
    for key in ("SHELFMARK_BASE_URL", "SHELFMARK_USERNAME", "SHELFMARK_PASSWORD"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / "env.json"
    env_file.write_text(
        json.dumps({
            "SHELFMARK_BASE_URL": "http://198.51.100.30:8084/",
            "SHELFMARK_USERNAME": "shelf-admin",
            "SHELFMARK_PASSWORD": "shelf-password",
        }),
        encoding="utf-8",
    )
    assert scs.get_shelfmark_config(env_file) == (
        "http://198.51.100.30:8084",
        "shelf-admin",
        "shelf-password",
    )

    monkeypatch.setenv("SHELFMARK_BASE_URL", "https://198.51.100.31:8084/")
    assert scs.get_shelfmark_config(env_file) == (
        "https://198.51.100.31:8084",
        "shelf-admin",
        "shelf-password",
    )

    monkeypatch.delenv("SHELFMARK_BASE_URL", raising=False)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    assert scs.get_shelfmark_config(bad_file) is None
    assert scs.get_shelfmark_config(tmp_path / "missing.json") is None


def test_fetch_shelfmark_status_auth_and_soft_fail(monkeypatch):
    base_url = "http://198.51.100.30:8084"
    monkeypatch.setattr(scs, "get_shelfmark_config", lambda: None)
    assert scs._fetch_shelfmark_status() == {}

    monkeypatch.setattr(scs, "get_shelfmark_config", lambda: (base_url, "admin", "secret"))

    class FakeShelfmarkSession:
        def __init__(
            self,
            login_status: int = 200,
            status_code: int = 200,
            status_payload: Any = None,
            raise_exc: Exception | None = None,
        ):
            self.login_status = login_status
            self.status_code = status_code
            self.status_payload = status_payload
            self.raise_exc = raise_exc
            self.cookies: dict[str, str] = {}
            self.calls: list[tuple[str, str, Any]] = []
            self.closed = False

        def post(self, url: str, json: Any = None, timeout: int = 30) -> FakeResponse:
            self.calls.append(("POST", url, json))
            if self.raise_exc:
                raise self.raise_exc
            if self.login_status < 400:
                self.cookies["session"] = "cookie-123"
            return FakeResponse({"ok": True}, status_code=self.login_status)

        def get(self, url: str, timeout: int = 30) -> FakeResponse:
            self.calls.append(("GET", url, dict(self.cookies)))
            if self.cookies.get("session") != "cookie-123":
                return FakeResponse({"error": "unauthorized"}, status_code=401)
            return FakeResponse(self.status_payload, status_code=self.status_code)

        def close(self) -> None:
            self.closed = True

    ok_payload = {"downloading": {"t1": {"title": "Cage of Souls", "progress": 55}}}
    session_holder: list[FakeShelfmarkSession] = []

    def make_session() -> FakeShelfmarkSession:
        s = FakeShelfmarkSession(status_payload=ok_payload)
        session_holder.append(s)
        return s

    monkeypatch.setattr(scs.requests, "Session", make_session)
    res = scs._fetch_shelfmark_status(http_client=None)
    assert res == ok_payload
    assert len(session_holder) == 1
    assert session_holder[0].closed is True
    assert session_holder[0].calls == [
        ("POST", f"{base_url}/api/auth/login", {"username": "admin", "password": "secret"}),
        ("GET", f"{base_url}/api/status", {"session": "cookie-123"}),
    ]

    # Fail soft on login error, status error, non-dict payload, or network exception
    assert scs._fetch_shelfmark_status(FakeShelfmarkSession(login_status=401)) == {}
    assert scs._fetch_shelfmark_status(FakeShelfmarkSession(status_code=500)) == {}
    assert scs._fetch_shelfmark_status(FakeShelfmarkSession(status_payload=["not", "a", "dict"])) == {}
    assert scs._fetch_shelfmark_status(FakeShelfmarkSession(raise_exc=RuntimeError("conn refused"))) == {}


def test_compute_book_progress_stages_shapes_and_priorities():
    book_card = {
        "media_type": "book",
        "request_kind": "book",
        "title": "Cage of Souls",
        "author": "Adrian Tchaikovsky",
        "current_status": "Processing",
    }
    audio_card = {
        "media_type": "book",
        "request_kind": "audiobook",
        "title": "The Lions of Al-Rassan",
        "author": "Guy Gavriel Kay",
        "current_status": "Processing",
    }

    # Terminal status -> None
    assert scs.compute_book_progress({**book_card, "current_status": "Available"}, {}) == (None, False)

    # Unmatched Processing vs Pending Approval
    unmatched_prog, unmatched_active = scs.compute_book_progress(book_card, {})
    assert unmatched_active is False
    assert unmatched_prog == (
        "⏳ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available in Calibre"
    )
    pending_prog, pending_active = scs.compute_book_progress(
        {**audio_card, "current_status": "Pending Approval"}, {}
    )
    assert pending_active is False
    assert pending_prog == (
        "⬜ Searching\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available on Plex Audiobooks"
    )

    # Queued (list-of-dicts bucket)
    queued_status = {
        "queued": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky", "status_message": "Waiting slot"}],
    }
    q_prog, q_active = scs.compute_book_progress(book_card, queued_status)
    assert q_active is True
    assert q_prog == (
        "⏳ Searching (Queued · Waiting slot)\n"
        "⬜ Downloading\n"
        "⬜ Importing\n"
        "⬜ Available in Calibre"
    )

    # Locating / Resolving (dict-by-task-id bucket)
    locating_status = {
        "locating": {
            "task-1": {
                "title": "The Lions of Al-Rassan",
                "author": "Guy Gavriel Kay",
                "status_message": "Checking mirrors",
                "retry_count": 2,
                "max_retries": 3,
            }
        }
    }
    loc_prog, loc_active = scs.compute_book_progress(audio_card, locating_status)
    assert loc_active is True
    assert "⏳ Searching (Retry 2/3 · Checking mirrors)" in loc_prog
    assert "⬜ Available on Plex Audiobooks" in loc_prog

    # Downloading with percentage bar + status_message + clamping out-of-range/NaN
    dl_status = {
        "downloading": {
            "task-2": {
                "title": "Cage of Souls",
                "author": "Adrian Tchaikovsky",
                "progress": 64.6,
                "status_message": "Mirror 2 (1.4 MB/s)",
            }
        }
    }
    dl_prog, dl_active = scs.compute_book_progress(book_card, dl_status)
    assert dl_active is True
    assert dl_prog == (
        "✅ Searching\n"
        "⏳ Downloading (Mirror 2 (1.4 MB/s))\n"
        "▓▓▓▓▓▓░░░░ 65%\n"
        "⬜ Importing\n"
        "⬜ Available in Calibre"
    )

    for bad_val, expected_pct in ((float("nan"), "0%"), (None, "0%"), (-15, "0%"), (145, "100%"), ("40%", "40%")):
        clamped_prog, _ = scs.compute_book_progress(
            book_card,
            {"downloading": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky", "progress": bad_val}]},
        )
        assert expected_pct in clamped_prog

    # Complete -> Importing into Calibre/Plex
    comp_prog, comp_active = scs.compute_book_progress(
        audio_card,
        {"complete": {"t3": {"title": "The Lions of Al-Rassan", "author": "Guy Gavriel Kay"}}},
    )
    assert comp_active is True
    assert comp_prog == (
        "✅ Searching\n"
        "✅ Downloading\n"
        "⏳ Importing\n"
        "⬜ Available on Plex Audiobooks"
    )

    # Error -> has_active_queue=False, shows failure detail
    err_prog, err_active = scs.compute_book_progress(
        book_card,
        {"error": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky", "status_message": "No sources found"}]},
    )
    assert err_active is False
    assert err_prog == (
        "✅ Searching\n"
        "⚠️ Download Failed (No sources found)\n"
        "⬜ Importing\n"
        "⬜ Available in Calibre"
    )

    # Priority: downloading overrides error/queued for the same book
    priority_status = {
        "error": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky", "status_message": "Old fail"}],
        "queued": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky"}],
        "downloading": [{"title": "Cage of Souls", "author": "Adrian Tchaikovsky", "progress": 30}],
    }
    prio_prog, prio_active = scs.compute_book_progress(book_card, priority_status)
    assert prio_active is True
    assert "▓▓▓░░░░░░░ 30%" in prio_prog


def test_sync_seerr_cards_shelfmark_live_progress_and_empty_attachments(monkeypatch):
    monkeypatch.setattr(scs, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(scs.time, "sleep", lambda _sec: None)
    monkeypatch.setattr(
        scs.time,
        "time",
        lambda: datetime(2026, 12, 7, 12, 10, 0, tzinfo=UTC).timestamp(),
    )

    cdn_url = (
        "https://cdn.discordapp.com/attachments/1453427860793463000/"
        "1579378400739467325/hardcover_445946.jpg?ex=6b17&is=6b16&hm=abcd"
    )
    downloading_embed = _make_shelfmark_embed(
        title="Book Request Automatically Approved: Cage of Souls (2019)",
        author="Adrian Tchaikovsky",
        requested_by="iacoley",
        status="Processing",
    )
    downloading_embed["thumbnail"] = {"url": cdn_url, "width": 600, "height": 900}

    error_embed = _make_shelfmark_embed(
        title="Book Request Automatically Approved: Winds of Winter (2027)",
        author="George R. R. Martin",
        requested_by="ryan",
        status="Processing",
    )

    messages = [
        # Recent book downloading at 50% with empty attachments list (hidden Discord attachment)
        {
            "id": "msg-sm-dl",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-07T12:05:00Z",
            "attachments": [],
            "embeds": [downloading_embed],
        },
        # Older book (> 10m) in error bucket -> error progress kept, has_active_queue=False
        {
            "id": "msg-sm-err",
            "webhook_id": scs.DEFAULT_WEBHOOK_ID,
            "author": {"username": "Shelfmark"},
            "timestamp": "2026-12-07T11:30:00Z",
            "attachments": [],
            "embeds": [error_embed],
        },
    ]
    webhooks = [{"id": scs.DEFAULT_WEBHOOK_ID, "token": "wh-secret"}]

    status_calls = 0

    def fake_shelfmark_status() -> dict[str, Any]:
        nonlocal status_calls
        status_calls += 1
        return {
            "downloading": {
                "t-dl": {
                    "title": "Cage of Souls",
                    "author": "Adrian Tchaikovsky",
                    "progress": 50,
                    "status_message": "Downloading mirror 1",
                }
            },
            "error": [
                {
                    "title": "Winds of Winter",
                    "author": "George R. R. Martin",
                    "status_message": "Timeout",
                }
            ],
        }

    client = FakeHttpClient(messages, webhooks, [], {})
    res = scs.sync_seerr_cards(
        dry_run=False,
        http_client=client,
        calibre_fetcher=list,
        plex_audiobook_fetcher=list,
        shelfmark_status_fetcher=fake_shelfmark_status,
    )

    assert status_calls == 1
    assert res["errors"] == 0
    assert res["updated"] == 2
    assert res["tracked_states"] == {
        "msg-sm-dl": {
            "status": "Processing",
            "has_active_queue": True,
            "has_progress": True,
            "updated": True,
        },
        "msg-sm-err": {
            "status": "Processing",
            "has_active_queue": False,
            "has_progress": True,
            "updated": True,
        },
    }

    assert len(client.patch_calls) == 2
    _, dl_patch = client.patch_calls[0]
    dl_embed = dl_patch["embeds"][0]
    assert dl_embed["color"] == scs.COLOR_PROCESSING
    assert dl_embed["thumbnail"] == {"url": "attachment://hardcover_445946.jpg"}
    assert dl_embed["footer"]["text"] == "Status synced via Shelfmark • Processing"
    dl_fields = {f["name"]: f["value"] for f in dl_embed["fields"]}
    assert "▓▓▓▓▓░░░░░ 50%" in dl_fields["Progress"]
    assert "Downloading mirror 1" in dl_fields["Progress"]

    _, err_patch = client.patch_calls[1]
    err_fields = {f["name"]: f["value"] for f in err_patch["embeds"][0]["fields"]}
    assert "⚠️ Download Failed (Timeout)" in err_fields["Progress"]




