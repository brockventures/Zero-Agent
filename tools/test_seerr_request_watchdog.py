"""Unit tests for tools/seerr_request_watchdog.py and scheduler/sidecar wiring."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if sys.path[0] != REPO_ROOT:
    sys.path.insert(0, REPO_ROOT)

import tools.seerr_request_watchdog as srw
from tools import scheduler_tool, sidecars

TEST_SEERR_URL = "https://198.51.100.10:5055"
TEST_RADARR_URL = "http://198.51.100.10:7878"
TEST_SONARR_URL = "http://198.51.100.10:8989"
TEST_SEERR_KEY = "test-seerr-key"
TEST_RADARR_KEY = "test-radarr-key"
TEST_SONARR_KEY = "test-sonarr-key"
TEST_DISCORD_TOKEN = "test-discord-token"

FIXED_NOW_DT = datetime(2026, 11, 29, 18, 0, 0, tzinfo=UTC)
FIXED_NOW_TS = FIXED_NOW_DT.timestamp()


def _iso_ago(seconds: float) -> str:
    return datetime.fromtimestamp(FIXED_NOW_TS - seconds, tz=UTC).isoformat()


def _iso_ahead(seconds: float) -> str:
    return datetime.fromtimestamp(FIXED_NOW_TS + seconds, tz=UTC).isoformat()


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
    """In-memory HTTP client simulating Seerr, Radarr, Sonarr, and Discord v10."""

    def __init__(
        self,
        seerr_requests: list[dict[str, Any]] | None = None,
        seerr_details: dict[tuple[str, str], dict[str, Any]] | None = None,
        radarr_movies: dict[str, dict[str, Any]] | None = None,
        radarr_queue: list[dict[str, Any]] | None = None,
        sonarr_series: dict[str, dict[str, Any]] | None = None,
        sonarr_queue: list[dict[str, Any]] | None = None,
        discord_messages: list[dict[str, Any]] | None = None,
        post_status: int = 200,
    ):
        self.seerr_requests = seerr_requests or []
        self.seerr_details = seerr_details or {}
        self.radarr_movies = radarr_movies or {}
        self.radarr_queue = radarr_queue or []
        self.sonarr_series = sonarr_series or {}
        self.sonarr_queue = sonarr_queue or []
        self.discord_messages = discord_messages or []
        self.post_status = post_status
        self.get_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.post_calls: list[tuple[str, dict[str, Any]]] = []

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> FakeResponse:
        self.get_calls.append((url, params))
        if url.endswith("/api/v1/request"):
            return FakeResponse({"results": self.seerr_requests, "pageInfo": {"pages": 1}})
        if "/api/v1/" in url:
            tail = url.split("/api/v1/", 1)[1]
            parts = tail.split("/", 1)
            if len(parts) == 2 and (parts[0], parts[1]) in self.seerr_details:
                return FakeResponse(self.seerr_details[(parts[0], parts[1])])
            return FakeResponse({}, status_code=404)
        if url.startswith(TEST_RADARR_URL):
            if url.endswith("/api/v3/queue"):
                return FakeResponse({"records": self.radarr_queue})
            if "/api/v3/movie/" in url:
                mid = url.rsplit("/", 1)[-1]
                if mid in self.radarr_movies:
                    return FakeResponse(self.radarr_movies[mid])
                return FakeResponse({}, status_code=404)
        if url.startswith(TEST_SONARR_URL):
            if url.endswith("/api/v3/queue"):
                return FakeResponse({"records": self.sonarr_queue})
            if "/api/v3/series/" in url:
                sid = url.rsplit("/", 1)[-1]
                if sid in self.sonarr_series:
                    return FakeResponse(self.sonarr_series[sid])
                return FakeResponse({}, status_code=404)
        if "/channels/" in url and url.endswith("/messages"):
            return FakeResponse(self.discord_messages)
        return FakeResponse({}, status_code=404)

    def post(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        timeout: int = 30,
    ) -> FakeResponse:
        self.post_calls.append((url, json or {}))
        return FakeResponse({"id": f"posted-{len(self.post_calls)}"}, status_code=self.post_status)


@pytest.fixture
def configured_env(monkeypatch):
    monkeypatch.setenv("SEERR_BASE_URL", TEST_SEERR_URL)
    monkeypatch.setenv("SEERR_API_KEY", TEST_SEERR_KEY)
    monkeypatch.setenv("RADARR_BASE_URL", TEST_RADARR_URL)
    monkeypatch.setenv("RADARR_API_KEY", TEST_RADARR_KEY)
    monkeypatch.setenv("SONARR_BASE_URL", TEST_SONARR_URL)
    monkeypatch.setenv("SONARR_API_KEY", TEST_SONARR_KEY)
    monkeypatch.setattr(srw, "get_discord_token", lambda: TEST_DISCORD_TOKEN)
    monkeypatch.setattr(srw, "resolve_nas_config", lambda: ("198.51.100.10", "198.51.100.20", "22", "svc", "/tmp/k"))


def _make_seerr_card_message(
    msg_id: str,
    title: str,
    media_kind: str = "Movie",
    requested_by: str = "alex_plex",
    poster_url: str = "https://image.tmdb.org/t/p/w600_and_h900_bestv2/poster1.jpg",
    ts: str | None = None,
) -> dict[str, Any]:
    return {
        "id": msg_id,
        "webhook_id": "1453553876241350687",
        "timestamp": ts or _iso_ago(1800),
        "embeds": [
            {
                "title": f"{media_kind} Request Automatically Approved: {title}",
                "fields": [
                    {"name": "Requested By", "value": requested_by, "inline": True},
                    {"name": "Request Status", "value": "Processing", "inline": True},
                ],
                "thumbnail": {"url": poster_url},
            }
        ],
    }


def test_classify_request_failed_and_stuck():
    # (a) Failed (status == 4)
    failed_req = {
        "id": 101,
        "status": 4,
        "createdAt": _iso_ago(600),
        "requestedBy": {"plexUsername": "chris_plex"},
        "media": {"mediaType": "movie", "tmdbId": 500, "status": 3},
    }
    f_failed = srw.classify_request(
        failed_req,
        detail={"title": "Heat", "releaseDate": "1995-12-15"},
        now_ts=FIXED_NOW_TS,
    )
    assert f_failed is not None
    assert f_failed["category"] == "failed"
    assert f_failed["requester"] == "chris_plex"
    assert f_failed["title_display"] == "Heat (1995)"

    # (b1) Stuck pending > 2h vs <= 2h
    pending_fresh = {
        "id": 102,
        "status": 1,
        "createdAt": _iso_ago(7200),
        "requestedBy": {"plexUsername": "alex_plex"},
        "media": {"mediaType": "movie", "tmdbId": 501, "status": 2},
    }
    assert srw.classify_request(pending_fresh, now_ts=FIXED_NOW_TS) is None

    pending_stuck = dict(pending_fresh, createdAt=_iso_ago(7201))
    f_pending = srw.classify_request(pending_stuck, detail={"title": "Arrival"}, now_ts=FIXED_NOW_TS)
    assert f_pending is not None
    assert f_pending["category"] == "stuck"

    # (b2) Stuck approved with media.status == 1 and no externalServiceId > 1h vs <= 1h
    unlinked_fresh = {
        "id": 103,
        "status": 2,
        "createdAt": _iso_ago(3600),
        "requestedBy": {"plexUsername": "jordan_plex"},
        "media": {"mediaType": "tv", "tmdbId": 600, "status": 1, "externalServiceId": None},
    }
    assert srw.classify_request(unlinked_fresh, now_ts=FIXED_NOW_TS) is None

    unlinked_stuck = dict(unlinked_fresh, createdAt=_iso_ago(3660))
    f_unlinked = srw.classify_request(unlinked_stuck, detail={"name": "Severance"}, now_ts=FIXED_NOW_TS)
    assert f_unlinked is not None
    assert f_unlinked["category"] == "stuck"
    assert f_unlinked["service_name"] == "Sonarr"


def test_classify_request_not_available_yet_and_not_found_movie_and_tv():
    # (c) Movie unreleased (announced / future digitalRelease)
    movie_unreleased_req = {
        "id": 201,
        "status": 2,
        "createdAt": _iso_ago(3600),
        "requestedBy": {"plexUsername": "sam_plex"},
        "media": {"mediaType": "movie", "tmdbId": 700, "status": 3, "externalServiceId": 11},
    }
    radarr_unreleased = {
        "id": 11,
        "title": "Dune: Messiah",
        "year": 2027,
        "status": "announced",
        "hasFile": False,
        "sizeOnDisk": 0,
        "isAvailable": False,
        "digitalRelease": _iso_ahead(86400 * 30),
    }
    f_unrel = srw.classify_request(
        movie_unreleased_req,
        arr_entity=radarr_unreleased,
        in_queue=False,
        now_ts=FIXED_NOW_TS,
    )
    assert f_unrel is not None
    assert f_unrel["category"] == "not_available_yet"
    assert f_unrel["release_hint"] is not None

    # In queue -> NOT flagged
    assert (
        srw.classify_request(
            movie_unreleased_req,
            arr_entity=radarr_unreleased,
            in_queue=True,
            now_ts=FIXED_NOW_TS,
        )
        is None
    )

    # (d) Movie already released, > 15m old, 0 files, not in queue -> not_found
    movie_released_req = {
        "id": 202,
        "status": 2,
        "createdAt": _iso_ago(1200),  # 20m
        "requestedBy": {"plexUsername": "sam_plex"},
        "media": {"mediaType": "movie", "tmdbId": 701, "status": 3, "externalServiceId": 12},
    }
    radarr_released = {
        "id": 12,
        "title": "Obscure Indie",
        "year": 2019,
        "status": "released",
        "hasFile": False,
        "sizeOnDisk": 0,
        "isAvailable": True,
    }
    f_nf = srw.classify_request(
        movie_released_req,
        arr_entity=radarr_released,
        in_queue=False,
        now_ts=FIXED_NOW_TS,
    )
    assert f_nf is not None
    assert f_nf["category"] == "not_found"

    # <= 15m old -> give Radarr time to grab -> None
    movie_too_young = dict(movie_released_req, createdAt=_iso_ago(600))
    assert (
        srw.classify_request(
            movie_too_young,
            arr_entity=radarr_released,
            in_queue=False,
            now_ts=FIXED_NOW_TS,
        )
        is None
    )

    # Has file -> None
    assert (
        srw.classify_request(
            movie_released_req,
            arr_entity=dict(radarr_released, hasFile=True, sizeOnDisk=1024),
            in_queue=False,
            now_ts=FIXED_NOW_TS,
        )
        is None
    )

    # TV unaired season 2 (even if season 1 already has files!)
    tv_unrel_req = {
        "id": 203,
        "status": 2,
        "createdAt": _iso_ago(2400),
        "requestedBy": {"plexUsername": "pat_plex"},
        "seasons": [{"seasonNumber": 2, "status": 2}],
        "media": {"mediaType": "tv", "tmdbId": 800, "status": 4, "externalServiceId": 21},
    }
    sonarr_partial = {
        "id": 21,
        "title": "SciFi Show",
        "year": 2024,
        "status": "continuing",
        "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 8, "episodeCount": 8}},
            {
                "seasonNumber": 2,
                "statistics": {
                    "episodeFileCount": 0,
                    "episodeCount": 0,
                    "nextAiring": _iso_ahead(86400 * 14),
                },
            },
        ],
    }
    f_tv_unrel = srw.classify_request(
        tv_unrel_req,
        arr_entity=sonarr_partial,
        in_queue=False,
        now_ts=FIXED_NOW_TS,
    )
    assert f_tv_unrel is not None
    assert f_tv_unrel["category"] == "not_available_yet"

    # TV aired season 2 with 0 files and not in queue > 15m -> not_found
    sonarr_aired_missing = {
        "id": 21,
        "title": "SciFi Show",
        "year": 2024,
        "status": "ended",
        "seasons": [
            {"seasonNumber": 1, "statistics": {"episodeFileCount": 8, "episodeCount": 8}},
            {
                "seasonNumber": 2,
                "statistics": {
                    "episodeFileCount": 0,
                    "episodeCount": 10,
                    "previousAiring": _iso_ago(86400 * 5),
                },
            },
        ],
    }
    f_tv_nf = srw.classify_request(
        tv_unrel_req,
        arr_entity=sonarr_aired_missing,
        in_queue=False,
        now_ts=FIXED_NOW_TS,
    )
    assert f_tv_nf is not None
    assert f_tv_nf["category"] == "not_found"


def test_run_watchdog_all_states_reply_matching_and_dedup(tmp_path, configured_env):
    state_file = tmp_path / "seerr_request_watchdog_state.json"

    seerr_requests = [
        # 1. Failed (< 24h old) -> admin alert + user notice replying to card msg-101
        {
            "id": 101,
            "status": 4,
            "createdAt": _iso_ago(3600),
            "requestedBy": {"plexUsername": "alex_plex"},
            "media": {"mediaType": "movie", "tmdbId": 1001, "status": 3},
        },
        # 2. Stuck pending (> 2h) -> admin alert + direct user notice (no matching card)
        {
            "id": 102,
            "status": 1,
            "createdAt": _iso_ago(9000),
            "requestedBy": {"plexUsername": "taylor_plex"},
            "media": {"mediaType": "tv", "tmdbId": 1002, "status": 2},
        },
        # 3. Not available yet (unreleased movie) -> info notice only
        {
            "id": 103,
            "status": 2,
            "createdAt": _iso_ago(1800),
            "requestedBy": {"plexUsername": "jordan_plex"},
            "media": {"mediaType": "movie", "tmdbId": 1003, "status": 3, "externalServiceId": 301},
        },
        # 4. Not found (aired TV show, 0 files, not in queue, > 15m) -> info notice only
        {
            "id": 104,
            "status": 2,
            "createdAt": _iso_ago(2400),
            "requestedBy": {"plexUsername": "morgan_plex"},
            "media": {"mediaType": "tv", "tmdbId": 1004, "status": 3, "externalServiceId": 401},
        },
        # 5. In queue -> should be ignored
        {
            "id": 105,
            "status": 2,
            "createdAt": _iso_ago(2400),
            "requestedBy": {"plexUsername": "casey_plex"},
            "media": {"mediaType": "movie", "tmdbId": 1005, "status": 3, "externalServiceId": 302},
        },
    ]
    seerr_details = {
        ("movie", "1001"): {"title": "Solaris", "releaseDate": "1972-03-20", "posterPath": "/solaris.jpg"},
        ("tv", "1002"): {"name": "Lost Media Show", "firstAirDate": "2020-01-01", "posterPath": "/lost.jpg"},
        ("movie", "1003"): {"title": "Future Epic", "releaseDate": "2027-06-01", "posterPath": "/future.jpg"},
        ("tv", "1004"): {"name": "Rare Mini", "firstAirDate": "2010-05-01", "posterPath": "/rare.jpg"},
        ("movie", "1005"): {"title": "Downloading Movie", "releaseDate": "2022-01-01", "posterPath": "/dl.jpg"},
    }
    radarr_movies = {
        "301": {
            "id": 301,
            "title": "Future Epic",
            "year": 2027,
            "status": "announced",
            "hasFile": False,
            "sizeOnDisk": 0,
            "isAvailable": False,
        },
        "302": {
            "id": 302,
            "title": "Downloading Movie",
            "year": 2022,
            "status": "released",
            "hasFile": False,
            "sizeOnDisk": 0,
            "isAvailable": True,
        },
    }
    sonarr_series = {
        "401": {
            "id": 401,
            "title": "Rare Mini",
            "year": 2010,
            "status": "ended",
            "firstAired": "2010-05-01T00:00:00Z",
            "previousAiring": "2010-06-01T00:00:00Z",
            "statistics": {"episodeFileCount": 0, "episodeCount": 6, "totalEpisodeCount": 6},
        }
    }
    discord_messages = [
        _make_seerr_card_message(
            "msg-101",
            "Solaris (1972)",
            media_kind="Movie",
            requested_by="alex_plex",
            poster_url="https://image.tmdb.org/t/p/w600_and_h900_bestv2/solaris.jpg",
        )
    ]

    client = FakeHttpClient(
        seerr_requests=seerr_requests,
        seerr_details=seerr_details,
        radarr_movies=radarr_movies,
        radarr_queue=[{"movieId": 302}],
        sonarr_series=sonarr_series,
        sonarr_queue=[],
        discord_messages=discord_messages,
    )

    ok, summary, meta = srw.run_watchdog(
        state_file=state_file,
        http_client=client,
        now_ts=FIXED_NOW_TS,
    )
    assert ok is False  # failed + stuck are admin-actionable -> alerts #homelab
    assert "[FAILED]" in summary and "Solaris (1972)" in summary
    assert "[STUCK]" in summary and "Lost Media Show (2020)" in summary
    assert len(meta["findings"]) == 4
    assert len(client.post_calls) == 4

    # Verify Seerr poll used take=50&skip=0&sort=added
    req_call = next((params for url, params in client.get_calls if url.endswith("/api/v1/request")), None)
    assert req_call == {"take": 50, "skip": 0, "sort": "added"}

    # Verify reply matching for Solaris (msg-101) and direct post with title + requester for Lost Media Show
    posted_by_content = {body["content"]: body for _, body in client.post_calls}
    solaris_post = next(b for c, b in posted_by_content.items() if "Solaris (1972)" in c)
    assert solaris_post["message_reference"]["message_id"] == "msg-101"
    assert "alex_plex" in solaris_post["content"]

    lost_post = next(b for c, b in posted_by_content.items() if "Lost Media Show (2020)" in c)
    assert "message_reference" not in lost_post
    assert "taylor_plex" in lost_post["content"]

    # Second run: deduplicated -> nominal, 0 new posts
    client2 = FakeHttpClient(
        seerr_requests=seerr_requests,
        seerr_details=seerr_details,
        radarr_movies=radarr_movies,
        radarr_queue=[{"movieId": 302}],
        sonarr_series=sonarr_series,
        sonarr_queue=[],
        discord_messages=discord_messages,
    )
    ok2, summary2, meta2 = srw.run_watchdog(
        state_file=state_file,
        http_client=client2,
        now_ts=FIXED_NOW_TS + 900,
    )
    assert ok2 is True
    assert "nominal" in summary2.lower()
    assert len(meta2["findings"]) == 0
    assert len(client2.post_calls) == 0

    # Category transition on same request ID (103 transitions from not_available_yet -> not_found)
    radarr_movies_now_released = dict(radarr_movies)
    radarr_movies_now_released["301"] = {
        "id": 301,
        "title": "Future Epic",
        "year": 2027,
        "status": "released",
        "hasFile": False,
        "sizeOnDisk": 0,
        "isAvailable": True,
    }
    client3 = FakeHttpClient(
        seerr_requests=seerr_requests,
        seerr_details=seerr_details,
        radarr_movies=radarr_movies_now_released,
        radarr_queue=[{"movieId": 302}],
        sonarr_series=sonarr_series,
        sonarr_queue=[],
        discord_messages=discord_messages,
    )
    ok3, _, meta3 = srw.run_watchdog(
        state_file=state_file,
        http_client=client3,
        now_ts=FIXED_NOW_TS + 1800,
    )
    # Only informational notice ('not_found') -> returns True so #homelab is not paged
    assert ok3 is True
    assert len(meta3["findings"]) == 1
    assert meta3["findings"][0]["request_id"] == 103
    assert meta3["findings"][0]["category"] == "not_found"
    assert len(client3.post_calls) == 1


def test_first_run_seeds_historical_failed_requests_older_than_24h(tmp_path, configured_env):
    state_file = tmp_path / "seerr_request_watchdog_state.json"

    seerr_requests = [
        # Historical failed (> 24h) -> seeded & ignored on first run
        {
            "id": 901,
            "status": 4,
            "createdAt": _iso_ago(86400 * 3),
            "requestedBy": {"plexUsername": "old_user"},
            "media": {"mediaType": "movie", "tmdbId": 2001, "status": 3},
        },
        # Recent failed (<= 24h) -> alerts!
        {
            "id": 902,
            "status": 4,
            "createdAt": _iso_ago(3600 * 4),
            "requestedBy": {"plexUsername": "new_user"},
            "media": {"mediaType": "movie", "tmdbId": 2002, "status": 3},
        },
    ]
    seerr_details = {
        ("movie", "2001"): {"title": "Old Failure", "releaseDate": "2001-01-01"},
        ("movie", "2002"): {"title": "Fresh Failure", "releaseDate": "2024-01-01"},
    }
    client = FakeHttpClient(seerr_requests=seerr_requests, seerr_details=seerr_details)

    ok, summary, meta = srw.run_watchdog(
        state_file=state_file,
        http_client=client,
        now_ts=FIXED_NOW_TS,
    )
    assert ok is False
    assert meta["seeded_historical_failed"] == 1
    assert [f["request_id"] for f in meta["findings"]] == [902]
    assert "902" in summary and "901" not in summary
    assert len(client.post_calls) == 1

    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["alerted"]["901:failed"]["seeded"] is True
    assert saved["alerted"]["902:failed"]["seeded"] is False


def test_informational_only_returns_true_and_discord_error_not_cached(tmp_path, configured_env):
    state_file = tmp_path / "seerr_request_watchdog_state.json"
    seerr_requests = [
        {
            "id": 301,
            "status": 2,
            "createdAt": _iso_ago(3600),
            "requestedBy": {"plexUsername": "dana_plex"},
            "media": {"mediaType": "movie", "tmdbId": 3001, "status": 3, "externalServiceId": 501},
        }
    ]
    seerr_details = {("movie", "3001"): {"title": "Unreleased Film", "releaseDate": "2027-08-01"}}
    radarr_movies = {
        "501": {
            "id": 501,
            "title": "Unreleased Film",
            "year": 2027,
            "status": "announced",
            "hasFile": False,
            "sizeOnDisk": 0,
            "isAvailable": False,
        }
    }

    # Failing Discord POST should return False and NOT record alerted state
    fail_client = FakeHttpClient(
        seerr_requests=seerr_requests,
        seerr_details=seerr_details,
        radarr_movies=radarr_movies,
        post_status=500,
    )
    ok_fail, msg_fail, meta_fail = srw.run_watchdog(
        state_file=state_file,
        http_client=fail_client,
        now_ts=FIXED_NOW_TS,
    )
    assert ok_fail is False
    assert meta_fail["post_errors"] == 1
    assert "failed posting" in msg_fail.lower()
    saved_after_fail = json.loads(state_file.read_text(encoding="utf-8"))
    assert "301:not_available_yet" not in saved_after_fail["alerted"]

    # Succeeding Discord POST for informational notice returns True
    ok_client = FakeHttpClient(
        seerr_requests=seerr_requests,
        seerr_details=seerr_details,
        radarr_movies=radarr_movies,
        post_status=200,
    )
    ok_good, msg_good, meta_good = srw.run_watchdog(
        state_file=state_file,
        http_client=ok_client,
        now_ts=FIXED_NOW_TS + 60,
    )
    assert ok_good is True
    assert "posted 1 user notice" in msg_good
    assert len(meta_good["posted_notices"]) == 1


def test_sidecars_and_scheduler_registration(monkeypatch):
    defaults = {job["id"]: job for job in scheduler_tool.DEFAULT_JOBS}
    assert "seerr_request_watchdog" in defaults
    job = defaults["seerr_request_watchdog"]
    assert job["interval_seconds"] == 900
    assert job["channel_id"] == 1544955535722545253
    assert "seerr_requests" in job["prompt"]

    assert "seerr_request_watchdog" in scheduler_tool.SIDECAR_ALIASES
    assert "seerr_requests" in scheduler_tool.SIDECAR_ALIASES["seerr_request_watchdog"]

    monkeypatch.setattr(
        srw,
        "run_watchdog",
        lambda force=False, dry_run=False: (False, "⚠️ Seerr failed", {"findings": [1]}),
    )
    ok, msg = sidecars.run_seerr_request_watchdog(force=True, dry_run=True)
    assert ok is False
    assert msg == "⚠️ Seerr failed"

    monkeypatch.setattr(
        srw,
        "run_watchdog",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    ok_err, msg_err = sidecars.run_seerr_request_watchdog()
    assert ok_err is False
    assert "boom" in msg_err
